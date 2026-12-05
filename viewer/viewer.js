// 3D view of a traced pipe network, served by the QGIS plugin from 127.0.0.1.
//
// The plugin sends scene.json (pipe segments, pits, ground grid layout) and
// ground.bin (float32 heights). Coordinates are relative to scene.origin, with
// z up. Pipes and pits are drawn as instanced meshes (one draw call per kind),
// so tens of thousands of them stay smooth. Clicking one calls pick?... and
// the plugin highlights and zooms to that feature on the QGIS map. Ticking Map
// asks QGIS to draw its map (map?...) and lays that image on the ground.

import * as THREE from 'three';
import { MapControls } from 'three/addons/controls/MapControls.js';

THREE.Object3D.DEFAULT_UP.set(0, 0, 1);

const COLORS = {
  pipe: 0x3b6ea5,
  box: 0x2a9d8f,
  noSize: 0xa7a7a7,
  openPit: 0x8e44ad,      // purple, drawn square
  junctionPit: 0xf1c40f,  // yellow, drawn round
  selected: 0xff6a00,
  groundLow: 0x9fae84,
  groundHigh: 0xcbb08a,
};
const CLICK_SLOP_PX = 4;
const MAP_POLL_MS = 500;  // how often to ask whether QGIS has finished drawing the map
// The map stays lit, so slopes still show, but a little dimmed: the lights
// add up to slightly more than white on flat ground.
const MAP_TINT = 0.9;

const $ = (id) => document.getElementById(id);

function showOverlay(message, isError = false) {
  const overlay = $('overlay');
  overlay.textContent = message;
  overlay.classList.toggle('error', isError);
  overlay.hidden = false;
}

async function loadScene() {
  const response = await fetch('scene.json', { cache: 'no-store' });
  if (!response.ok) throw new Error(`scene.json: HTTP ${response.status}`);
  const data = await response.json();
  let heights = null;
  if (data.ground) {
    const ground = await fetch('ground.bin', { cache: 'no-store' });
    if (ground.ok) {
      heights = new Float32Array(await ground.arrayBuffer());
      if (heights.length !== data.ground.nx * data.ground.ny) heights = null;
    }
  }
  return { data, heights };
}

// ------------------------------------------------------------------ pipes
// Each segment becomes one instance of a unit cylinder (circular pipes) or a
// unit box (box culverts), stretched along the segment. ``layout(k, scale)``
// places them for vertical exaggeration k, with the whole cross-section grown
// by ``scale`` in every direction, so a round pipe stays round. The pipe's
// bottom stays on its stretched invert, where the pit floor is; with
// scale == k its top lands on the stretched obvert too. The box keeps its
// height axis as close to vertical as the segment allows. A rounded joint
// fills the notch a bend inside a pipe would otherwise leave on the outside
// of the corner.
const BEND_JOINT_MIN_DEG = 3;

function buildPipes(data) {
  const pipes = data.pipes;
  const xyz = data.segments.xyz;
  const segPipe = data.segments.pipe;
  const segCount = segPipe.length;

  let cylCount = 0;
  let boxCount = 0;
  for (let s = 0; s < segCount; s++) {
    if (pipes.box[segPipe[s]]) boxCount++; else cylCount++;
  }

  const material = new THREE.MeshLambertMaterial({ color: 0xffffff, side: THREE.DoubleSide });
  const cyl = new THREE.InstancedMesh(
    new THREE.CylinderGeometry(0.5, 0.5, 1, 16, 1, true), material, Math.max(cylCount, 1));
  const box = new THREE.InstancedMesh(new THREE.BoxGeometry(1, 1, 1), material, Math.max(boxCount, 1));
  cyl.count = cylCount;
  box.count = boxCount;

  const meshes = [cyl, box];
  const instancePipe = [new Int32Array(cylCount), new Int32Array(boxCount)];
  const segMesh = new Uint8Array(segCount);
  const segInstance = new Int32Array(segCount);
  const firstSeg = new Int32Array(pipes.id.length + 1).fill(-1);

  const color = new THREE.Color();
  const used = [0, 0];
  for (let s = 0; s < segCount; s++) {
    const p = segPipe[s];
    if (firstSeg[p] < 0) firstSeg[p] = s;
    const kind = pipes.box[p] ? 1 : 0;
    const instance = used[kind]++;
    meshes[kind].setColorAt(instance, color.setHex(pipeColor(pipes, p)));
    instancePipe[kind][instance] = p;
    segMesh[s] = kind;
    segInstance[s] = instance;
  }
  // Segments of one pipe are contiguous, so a pipe owns firstSeg[p]..firstSeg[next).
  for (let p = pipes.id.length - 1, next = segCount; p >= 0; p--) {
    if (firstSeg[p] < 0) firstSeg[p] = next; else next = firstSeg[p];
  }
  firstSeg[pipes.id.length] = segCount;

  // Joints at the bends inside a pipe; nearly straight runs need none.
  const minBend = THREE.MathUtils.degToRad(BEND_JOINT_MIN_DEG);
  const jointSeg = [];  // the segment each joint ends
  for (let s = 0; s + 1 < segCount; s++) {
    if (segPipe[s] !== segPipe[s + 1]) continue;
    const t = s + 1;
    const turn = Math.abs(Math.atan2(xyz[s * 6 + 4] - xyz[s * 6 + 1], xyz[s * 6 + 3] - xyz[s * 6])
      - Math.atan2(xyz[t * 6 + 4] - xyz[t * 6 + 1], xyz[t * 6 + 3] - xyz[t * 6]));
    if (Math.min(turn, 2 * Math.PI - turn) > minBend) jointSeg.push(s);
  }
  const joints = new THREE.InstancedMesh(
    new THREE.SphereGeometry(0.5, 12, 6), material, Math.max(jointSeg.length, 1));
  joints.count = jointSeg.length;
  meshes.push(joints);
  const jointPipe = new Int32Array(jointSeg.length);
  const firstJoint = new Int32Array(pipes.id.length + 1).fill(-1);
  jointSeg.forEach((s, j) => {
    const p = segPipe[s];
    jointPipe[j] = p;
    if (firstJoint[p] < 0) firstJoint[p] = j;
    joints.setColorAt(j, color.setHex(pipeColor(pipes, p)));
  });
  for (let p = pipes.id.length - 1, next = jointSeg.length; p >= 0; p--) {
    if (firstJoint[p] < 0) firstJoint[p] = next; else next = firstJoint[p];
  }
  firstJoint[pipes.id.length] = jointSeg.length;
  instancePipe.push(jointPipe);
  for (const mesh of meshes) if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;

  const a = new THREE.Vector3();
  const b = new THREE.Vector3();
  const along = new THREE.Vector3();
  const up = new THREE.Vector3();
  const side = new THREE.Vector3();
  const matrix = new THREE.Matrix4();

  function layout(k, scale) {
    for (let s = 0; s < segCount; s++) {
      const p = segPipe[s];
      // The segment ends are on the pipe's centre line (invert + height / 2).
      const lift = (scale - k) * pipes.size[p * 2 + 1] / 2;
      a.set(xyz[s * 6], xyz[s * 6 + 1], xyz[s * 6 + 2] * k + lift);
      b.set(xyz[s * 6 + 3], xyz[s * 6 + 4], xyz[s * 6 + 5] * k + lift);
      along.subVectors(b, a);
      const length = along.length();
      along.divideScalar(length);
      up.set(0, 0, 1).addScaledVector(along, -along.z);
      if (up.lengthSq() < 1e-8) up.set(1, 0, 0).addScaledVector(along, -along.x);
      up.normalize();
      side.crossVectors(along, up);
      matrix.makeBasis(side.multiplyScalar(pipes.size[p * 2] * scale), along.multiplyScalar(length),
        up.multiplyScalar(pipes.size[p * 2 + 1] * scale));
      matrix.setPosition(a.add(b).multiplyScalar(0.5));
      meshes[segMesh[s]].setMatrixAt(segInstance[s], matrix);
    }
    for (let j = 0; j < jointSeg.length; j++) {
      const s = jointSeg[j];
      const p = segPipe[s];
      const width = pipes.size[p * 2] * scale;
      const height = pipes.size[p * 2 + 1];
      matrix.makeScale(width, width, height * scale);
      matrix.setPosition(xyz[s * 6 + 3], xyz[s * 6 + 4], xyz[s * 6 + 5] * k + (scale - k) * height / 2);
      joints.setMatrixAt(j, matrix);
    }
    for (const mesh of meshes) {
      mesh.instanceMatrix.needsUpdate = true;
      mesh.computeBoundingSphere();
    }
  }

  function paint(p, hex) {
    color.setHex(hex);
    for (let s = firstSeg[p]; s < firstSeg[p + 1]; s++) {
      meshes[segMesh[s]].setColorAt(segInstance[s], color);
      meshes[segMesh[s]].instanceColor.needsUpdate = true;
    }
    for (let j = firstJoint[p]; j < firstJoint[p + 1]; j++) {
      joints.setColorAt(j, color);
      joints.instanceColor.needsUpdate = true;
    }
  }

  return {
    meshes,
    layout,
    pipeAt: (mesh, instanceId) => instancePipe[meshes.indexOf(mesh)][instanceId],
    highlight: (p, on) => paint(p, on ? COLORS.selected : pipeColor(pipes, p)),
  };
}

function pipeColor(pipes, p) {
  if (!pipes.sized[p]) return COLORS.noSize;
  return pipes.box[p] ? COLORS.box : COLORS.pipe;
}

// ------------------------------------------------------------------- pits
// Open pits (Q, C, R, ...) are square, turned to line up with their pipe;
// junction pits (Type NULL, blank or node) are round. ``layout(k, scale,
// pipeScale)`` runs a pit from its bottom to its top level stretched by the
// vertical exaggeration k, and makes it ``scale`` times its nominal plan size,
// but never narrower than the widest pipe meeting it as that pipe is drawn.
const PIT_WIDER_THAN_PIPE = 1.1;
function buildPits(data) {
  const pits = data.pits;
  const count = pits.id.length;
  let junctionCount = 0;
  for (let i = 0; i < count; i++) if (pits.junction[i]) junctionCount++;

  const material = new THREE.MeshLambertMaterial({ color: 0xffffff });
  const open = new THREE.InstancedMesh(
    new THREE.BoxGeometry(1, 1, 1), material, Math.max(count - junctionCount, 1));
  const junction = new THREE.InstancedMesh(
    new THREE.CylinderGeometry(0.5, 0.5, 1, 24, 1, false), material, Math.max(junctionCount, 1));
  open.count = count - junctionCount;
  junction.count = junctionCount;
  const meshes = [open, junction];

  const pitMesh = new Uint8Array(count);       // 0 open, 1 junction
  const pitInstance = new Int32Array(count);
  const instancePit = [new Int32Array(open.count), new Int32Array(junction.count)];
  const used = [0, 0];
  const color = new THREE.Color();
  for (let i = 0; i < count; i++) {
    const kind = pits.junction[i] ? 1 : 0;
    const instance = used[kind]++;
    meshes[kind].setColorAt(instance, color.setHex(pitColor(pits, i)));
    pitMesh[i] = kind;
    pitInstance[i] = instance;
    instancePit[kind][instance] = i;
  }
  for (const mesh of meshes) if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;

  const matrix = new THREE.Matrix4();
  function layout(k, scale, pipeScale) {
    for (let i = 0; i < count; i++) {
      const [x, y, bottom, top] = pits.xyz.slice(i * 4, i * 4 + 4);
      const height = Math.max(top - bottom, 0.05) * k;
      const pipeWidth = pits.pipeWidth ? pits.pipeWidth[i] : 0;
      const size = Math.max(data.pitDiameter * scale, PIT_WIDER_THAN_PIPE * pipeWidth * pipeScale);
      const heading = pits.heading ? pits.heading[i] : 0;
      const c = Math.cos(heading) * size;
      const s = Math.sin(heading) * size;
      // The shape's own up axis (y) is turned to point up (z), and its sides
      // to run along the pipe's plan direction.
      matrix.set(
        c, 0, s, x,
        s, 0, -c, y,
        0, height, 0, (bottom + top) / 2 * k,
        0, 0, 0, 1);
      meshes[pitMesh[i]].setMatrixAt(pitInstance[i], matrix);
    }
    for (const mesh of meshes) {
      mesh.instanceMatrix.needsUpdate = true;
      mesh.computeBoundingSphere();
    }
  }

  return {
    meshes,
    layout,
    pitAt: (mesh, instanceId) => instancePit[meshes.indexOf(mesh)][instanceId],
    setVisible: (visible) => { for (const mesh of meshes) mesh.visible = visible; },
    highlight: (i, on) => {
      const mesh = meshes[pitMesh[i]];
      mesh.setColorAt(pitInstance[i], color.setHex(on ? COLORS.selected : pitColor(pits, i)));
      mesh.instanceColor.needsUpdate = true;
    },
  };
}

function pitColor(pits, i) {
  return pits.junction[i] ? COLORS.junctionPit : COLORS.openPit;
}

// ----------------------------------------------------------------- ground
// ``grid.map`` is where the QGIS map image lies, [west, south, east, north].
// Its uv runs from the north-west corner, like the image's rows, so the image
// needs no flipping.
function buildGround(grid, heights, originZ) {
  const { nx, ny, dx, dy, x0, y0 } = grid;
  const positions = new Float32Array(nx * ny * 3);
  const colors = new Float32Array(nx * ny * 3);
  const uvs = grid.map ? new Float32Array(nx * ny * 2) : null;
  const [west, south, east, north] = grid.map || [0, 0, 1, 1];

  let low = Infinity;
  let high = -Infinity;
  for (const h of heights) {
    if (Number.isFinite(h)) { if (h < low) low = h; if (h > high) high = h; }
  }
  if (!Number.isFinite(low)) return null;
  const span = Math.max(high - low, 1e-6);
  const lowColor = new THREE.Color(COLORS.groundLow);
  const highColor = new THREE.Color(COLORS.groundHigh);
  const color = new THREE.Color();

  for (let r = 0; r < ny; r++) {
    for (let c = 0; c < nx; c++) {
      const i = r * nx + c;
      const h = heights[i];
      const valid = Number.isFinite(h);
      const x = x0 + c * dx;
      const y = y0 - r * dy;
      positions[i * 3] = x;
      positions[i * 3 + 1] = y;
      positions[i * 3 + 2] = valid ? h - originZ : 0;
      if (uvs) {
        uvs[i * 2] = (x - west) / (east - west);
        uvs[i * 2 + 1] = (north - y) / (north - south);
      }
      color.lerpColors(lowColor, highColor, valid ? (h - low) / span : 0);
      color.toArray(colors, i * 3);
    }
  }

  // Two triangles per cell, each dropped where a corner has no data.
  const index = [];
  const ok = (i) => Number.isFinite(heights[i]);
  for (let r = 0; r < ny - 1; r++) {
    for (let c = 0; c < nx - 1; c++) {
      const nw = r * nx + c;
      const ne = nw + 1;
      const sw = nw + nx;
      const se = sw + 1;
      if (ok(nw) && ok(sw) && ok(ne)) index.push(nw, sw, ne);
      if (ok(ne) && ok(sw) && ok(se)) index.push(ne, sw, se);
    }
  }
  if (!index.length) return null;

  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute('color', new THREE.BufferAttribute(colors, 3));
  if (uvs) geometry.setAttribute('uv', new THREE.BufferAttribute(uvs, 2));
  geometry.setIndex(new THREE.BufferAttribute(new Uint32Array(index), 1));
  geometry.computeVertexNormals();

  const material = new THREE.MeshLambertMaterial({ vertexColors: true, side: THREE.DoubleSide });
  const mesh = new THREE.Mesh(geometry, material);
  return { mesh, low: low - originZ, high: high - originZ };
}

function setGroundOpacity(ground, percent) {
  const material = ground.mesh.material;
  const opacity = percent / 100;
  const transparent = opacity < 1;
  // A see-through ground must not hide the pipes behind it in the depth buffer.
  if (material.transparent !== transparent) material.needsUpdate = true;
  material.transparent = transparent;
  material.depthWrite = !transparent;
  material.opacity = opacity;
  ground.mesh.visible = $('show-ground').checked && opacity > 0;
}

// The QGIS map in place of the height colours, or back to them with null.
function setGroundMap(ground, texture) {
  const material = ground.mesh.material;
  material.map = texture;
  material.vertexColors = !texture;
  material.color.setScalar(texture ? MAP_TINT : 1);
  material.needsUpdate = true;
}

// ------------------------------------------------------------------- main
// Long names such as layer names wrap after an underscore rather than
// mid-word.
function breakable(text) {
  return text.split('_').flatMap((part, i) => (i ? ['_', document.createElement('wbr'), part] : [part]));
}

async function main() {
  let scene;
  try {
    scene = await loadScene();
  } catch (error) {
    showOverlay(`Could not load the 3D scene from QGIS (${error.message}). ` +
      'Open the 3D view again from the plugin.', true);
    return;
  }
  const { data, heights } = scene;
  if (!data.segments || !data.segments.pipe.length) {
    showOverlay('There are no pipes with invert levels to draw.', true);
    return;
  }

  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, logarithmicDepthBuffer: true });
  } catch (error) {
    showOverlay('This browser could not start 3D graphics (WebGL). ' +
      'Try a current version of Chrome, Edge or Firefox.', true);
    return;
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(window.innerWidth, window.innerHeight);
  renderer.setClearColor(0x000000, 0);
  $('view').appendChild(renderer.domElement);

  const scene3d = new THREE.Scene();
  // The ground is stretched by world.scale.z, the vertical exaggeration.
  // Pipes and pits sit outside it and lay themselves out for it, with their
  // own size sliders, so they stay round instead of being squashed.
  const world = new THREE.Group();
  world.scale.z = Number($('exag').value);
  $('exag-value').textContent = `${world.scale.z}×`;
  scene3d.add(world);
  scene3d.add(new THREE.HemisphereLight(0xffffff, 0x8c7b68, 1.8));
  const sun = new THREE.DirectionalLight(0xffffff, 2.2);
  sun.position.set(-1, 1, 1.5);  // from the north-west, like a hillshade
  scene3d.add(sun);

  const pipes = buildPipes(data);
  for (const mesh of pipes.meshes) scene3d.add(mesh);
  const pits = buildPits(data);
  for (const mesh of pits.meshes) scene3d.add(mesh);
  const sizes = { pipe: Number($('pipe-size').value), pit: Number($('pit-size').value) };
  function layoutNetwork() {
    pipes.layout(world.scale.z, sizes.pipe);
    pits.layout(world.scale.z, sizes.pit, sizes.pipe);
  }
  layoutNetwork();
  let layoutPending = false;  // lay out again before the next frame
  const ground = data.ground && heights ? buildGround(data.ground, heights, data.origin[2]) : null;
  if (ground) world.add(ground.mesh);

  // ---- camera and controls
  const bounds = new THREE.Box3();
  const xyz = data.segments.xyz;
  for (let i = 0; i < xyz.length; i += 3) bounds.expandByPoint(new THREE.Vector3(xyz[i], xyz[i + 1], xyz[i + 2]));
  for (let i = 0; i < data.pits.xyz.length; i += 4) {
    const [x, y, bottom, top] = data.pits.xyz.slice(i, i + 4);
    bounds.expandByPoint(new THREE.Vector3(x, y, bottom));
    bounds.expandByPoint(new THREE.Vector3(x, y, top));
  }
  const planSize = Math.max(bounds.max.x - bounds.min.x, bounds.max.y - bounds.min.y, 20);

  const camera = new THREE.PerspectiveCamera(45, window.innerWidth / window.innerHeight, 0.05, planSize * 50 + 2000);
  const controls = new MapControls(camera, renderer.domElement);
  controls.zoomToCursor = true;
  controls.maxDistance = planSize * 10;
  // Keep the view centre within about one network width of the network, so a
  // fast pan or a zoom towards the horizon can't lose it. ``fitView`` sets
  // ``controls.cursor`` to the network's centre.
  controls.maxTargetRadius = planSize;

  const corner = new THREE.Vector3();
  const back = new THREE.Vector3();
  const right = new THREE.Vector3();
  const up = new THREE.Vector3();
  const viewDirection = new THREE.Vector3();
  // Look at the network from ``direction`` (pointing from the network towards
  // the camera), as close as it can be with every corner of the network still
  // on screen.
  function fitView(direction) {
    const k = world.scale.z;
    const centre = bounds.getCenter(new THREE.Vector3());
    centre.z *= k;
    controls.cursor.copy(centre);
    back.copy(direction).normalize();
    camera.position.copy(centre).add(back);
    camera.lookAt(centre);
    camera.updateMatrixWorld();
    right.setFromMatrixColumn(camera.matrixWorld, 0);
    up.setFromMatrixColumn(camera.matrixWorld, 1);
    const tanV = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
    const tanH = tanV * camera.aspect;
    let distance = 0;
    for (let i = 0; i < 8; i++) {
      corner.set(i & 1 ? bounds.max.x : bounds.min.x, i & 2 ? bounds.max.y : bounds.min.y,
        (i & 4 ? bounds.max.z : bounds.min.z) * k).sub(centre);
      const toward = corner.dot(back);
      distance = Math.max(distance,
        toward + Math.abs(corner.dot(right)) / tanH,
        toward + Math.abs(corner.dot(up)) / tanV);
    }
    controls.target.copy(centre);
    camera.position.copy(centre).addScaledVector(back, distance * 1.08);
    controls.update();
  }

  // The starting view: from the south, 50° above the horizon.
  function resetView() {
    const elevation = THREE.MathUtils.degToRad(50);
    fitView(viewDirection.set(0, -Math.cos(elevation), Math.sin(elevation)));
  }

  // The whole network on screen, keeping the current viewing angle.
  function zoomToExtent() {
    fitView(viewDirection.subVectors(camera.position, controls.target));
  }

  // ---- render on demand (no constant redraw, easy on laptop batteries)
  let frameQueued = false;
  const north = $('north-arrow');
  const northA = new THREE.Vector3();
  const northB = new THREE.Vector3();
  function render() {
    frameQueued = false;
    if (layoutPending) {
      layoutPending = false;
      layoutNetwork();
    }
    renderer.render(scene3d, camera);
    // Rotate the north arrow to where map north points on screen.
    northA.copy(controls.target).project(camera);
    northB.copy(controls.target).add(new THREE.Vector3(0, planSize * 0.01, 0)).project(camera);
    const angle = Math.atan2(northB.x - northA.x, (northB.y - northA.y) / camera.aspect);
    north.setAttribute('transform', `rotate(${THREE.MathUtils.radToDeg(angle)})`);
  }
  function requestRender() {
    if (!frameQueued) { frameQueued = true; requestAnimationFrame(render); }
  }
  controls.addEventListener('change', requestRender);
  window.addEventListener('resize', () => {
    camera.aspect = window.innerWidth / window.innerHeight;
    camera.updateProjectionMatrix();
    renderer.setSize(window.innerWidth, window.innerHeight);
    requestRender();
  });

  // ---- panel controls
  $('title').textContent = data.title || '3D network';
  document.title = data.title ? `3D: ${data.title}` : '3D Network View';
  const statsParts = [
    `${data.pipes.id.length.toLocaleString()} pipes`,
    `${data.pits.id.length.toLocaleString()} pits`,
  ];
  if (ground) statsParts.push(`ground ${Math.max(data.ground.dx, data.ground.dy).toFixed(1)} m grid`);
  let statsText = statsParts.join(', ');
  if (data.skipped) statsText += `. ${data.skipped} pipe(s) not drawn (no invert).`;
  $('stats').textContent = statsText;

  $('exag').addEventListener('input', (event) => {
    const k = Number(event.target.value);
    const ratio = k / world.scale.z;
    world.scale.z = k;
    world.updateMatrixWorld(true);
    layoutPending = true;
    controls.target.z *= ratio;
    controls.cursor.z *= ratio;
    camera.position.z *= ratio;
    controls.update();
    $('exag-value').textContent = `${k}×`;
    requestRender();
  });
  for (const kind of ['pipe', 'pit']) {
    $(`${kind}-size`).addEventListener('input', (event) => {
      sizes[kind] = Number(event.target.value);
      $(`${kind}-size-value`).textContent = `${sizes[kind]}×`;
      layoutPending = true;
      requestRender();
    });
    $(`${kind}-size-value`).textContent = `${sizes[kind]}×`;
  }
  $('opacity').addEventListener('input', (event) => {
    $('opacity-value').textContent = `${event.target.value}%`;
    if (ground) setGroundOpacity(ground, Number(event.target.value));
    requestRender();
  });
  $('show-ground').addEventListener('change', () => {
    if (ground) setGroundOpacity(ground, Number($('opacity').value));
    requestRender();
  });
  $('show-pits').addEventListener('change', (event) => {
    pits.setVisible(event.target.checked);
    requestRender();
  });
  $('reset').addEventListener('click', () => { resetView(); requestRender(); });
  $('zoom-full').addEventListener('click', () => { zoomToExtent(); requestRender(); });
  window.addEventListener('keydown', (event) => {
    if (event.key === 'Home') {
      event.preventDefault();  // or a focused slider jumps to its minimum
      zoomToExtent();
      requestRender();
    }
    if (event.key === 'Escape') { clearSelection(); requestRender(); }
  });
  if (ground) {
    setGroundOpacity(ground, Number($('opacity').value));
  } else {
    for (const id of ['opacity', 'show-ground', 'show-map']) $(id).disabled = true;
    $('opacity-value').textContent = 'no DEM';
  }

  // ---- the QGIS map on the ground
  // Each tick has QGIS draw the map afresh, so it shows what the QGIS map
  // shows now; the last one stays up meanwhile.
  let mapTexture = null;
  let mapRequest = 0;
  const wait = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

  async function fetchMapImage(request) {
    let url = `map?scene=${data.sceneId}&draw=1`;
    for (;;) {
      let response;
      try {
        response = await fetch(url, { cache: 'no-store' });
      } catch (error) {
        throw new Error('Could not reach QGIS. Is QGIS still open with the plugin loaded?');
      }
      if (request !== mapRequest) return null;
      if (response.status === 202) {
        url = `map?scene=${data.sceneId}`;
        await wait(MAP_POLL_MS);
        if (request !== mapRequest) return null;
        continue;
      }
      if (!response.ok) {
        const reply = await response.json().catch(() => ({}));
        throw new Error(reply.message || `QGIS could not draw the map (HTTP ${response.status}).`);
      }
      return createImageBitmap(await response.blob());
    }
  }

  async function showMap() {
    const request = ++mapRequest;
    if (mapTexture) setGroundMap(ground, mapTexture);
    $('map-status').textContent = 'QGIS is drawing the map…';
    let bitmap;
    try {
      bitmap = await fetchMapImage(request);
    } catch (error) {
      if (request !== mapRequest) return;
      $('map-status').textContent = error.message;
      $('show-map').checked = false;
      setGroundMap(ground, null);
      requestRender();
      return;
    }
    if (!bitmap) return;
    if (request !== mapRequest) { bitmap.close(); return; }
    const texture = new THREE.Texture(bitmap);
    texture.flipY = false;
    texture.colorSpace = THREE.SRGBColorSpace;
    texture.anisotropy = renderer.capabilities.getMaxAnisotropy();  // sharp at low angles
    texture.needsUpdate = true;
    if (mapTexture) {
      mapTexture.dispose();
      mapTexture.image.close();
    }
    mapTexture = texture;
    setGroundMap(ground, texture);
    $('map-status').textContent = '';
    requestRender();
  }

  $('show-map').addEventListener('change', (event) => {
    if (event.target.checked) {
      // The map is laid on the ground, so show the ground.
      if (!$('show-ground').checked) {
        $('show-ground').checked = true;
        setGroundOpacity(ground, Number($('opacity').value));
      }
      showMap();
    } else {
      mapRequest++;  // stop waiting for one being drawn
      setGroundMap(ground, null);
      $('map-status').textContent = '';
    }
    requestRender();
  });

  const legend = [
    ['Circular pipe', COLORS.pipe, ''],
    ['Box culvert', COLORS.box, ''],
    ['Open pit (Q, C, R ...)', COLORS.openPit, 'pit'],
    ['Junction pit', COLORS.junctionPit, 'pit round'],
    ['Selected', COLORS.selected, ''],
  ];
  if (data.pipes.sized.includes(0)) legend.splice(2, 0, ['No size (0.15 m assumed)', COLORS.noSize, '']);
  $('legend').innerHTML = legend.map(([label, hex, kind]) =>
    `<div><span class="swatch ${kind}" style="background:#${hex.toString(16).padStart(6, '0')}"></span>${label}</div>`
  ).join('');

  // ---- picking
  let selected = null;  // { kind: 'pipe' | 'pit', index }
  let pickRequest = 0;
  const raycaster = new THREE.Raycaster();
  const pointer = new THREE.Vector2();
  let down = null;

  function clearSelection() {
    if (selected) {
      (selected.kind === 'pipe' ? pipes : pits).highlight(selected.index, false);
      selected = null;
    }
    $('info').style.display = 'none';
  }

  function select(kind, index) {
    clearSelection();
    selected = { kind, index };
    (kind === 'pipe' ? pipes : pits).highlight(index, true);
    $('info-title').textContent = (kind === 'pipe' ? data.pipes.id : data.pits.id)[index];
    $('info-rows').innerHTML = '';
    $('info-status').textContent = 'Finding it on the QGIS map…';
    $('info').style.display = 'block';
    showInQgis(kind, index);
  }

  async function showInQgis(kind, index) {
    const request = ++pickRequest;
    let reply;
    try {
      const response = await fetch(`pick?scene=${data.sceneId}&kind=${kind}&i=${index}`, { cache: 'no-store' });
      reply = await response.json();
    } catch (error) {
      reply = { ok: false, message: 'Could not reach QGIS. Is QGIS still open with the plugin loaded?' };
    }
    if (request !== pickRequest) return;  // a newer click has taken over
    const rows = $('info-rows');
    rows.innerHTML = '';
    for (const [label, value] of reply.rows || []) {
      const tr = rows.insertRow();
      tr.insertCell().textContent = label;
      tr.insertCell().append(...breakable(String(value)));
    }
    $('info-status').textContent = reply.ok ? 'Shown on the QGIS map.' : (reply.message || 'QGIS could not show it.');
  }

  renderer.domElement.addEventListener('pointerdown', (event) => {
    down = { x: event.clientX, y: event.clientY, button: event.button };
  });
  // The pipe or pit under the mouse, or ``undefined``.
  function hitAt(event) {
    const rect = renderer.domElement.getBoundingClientRect();
    pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1,
      -((event.clientY - rect.top) / rect.height) * 2 + 1);
    raycaster.setFromCamera(pointer, camera);
    const targets = pipes.meshes.filter((mesh) => mesh.count > 0);
    for (const mesh of pits.meshes) if (mesh.visible && mesh.count > 0) targets.push(mesh);
    return raycaster.intersectObjects(targets, false)[0];
  }

  renderer.domElement.addEventListener('pointerup', (event) => {
    if (!down || down.button !== 0 || event.button !== 0) return;
    const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y);
    down = null;
    if (moved > CLICK_SLOP_PX) return;  // that was a pan, not a click

    const hit = hitAt(event);
    if (!hit) {
      clearSelection();
    } else if (pits.meshes.includes(hit.object)) {
      select('pit', pits.pitAt(hit.object, hit.instanceId));
    } else {
      select('pipe', pipes.pipeAt(hit.object, hit.instanceId));
    }
    requestRender();
  });
  // Double-click empty space to zoom to everything, as in the long section.
  renderer.domElement.addEventListener('dblclick', (event) => {
    if (hitAt(event)) return;
    zoomToExtent();
    requestRender();
  });
  $('close-info').addEventListener('click', () => { clearSelection(); requestRender(); });

  // ---- go
  resetView();
  for (const id of ['controls', 'help', 'north', 'zoom-full']) $(id).hidden = false;
  $('overlay').hidden = true;
  requestRender();
  window.__viewer = { camera, controls, scene: scene3d, requestRender, bounds };  // for debugging
}

main();
