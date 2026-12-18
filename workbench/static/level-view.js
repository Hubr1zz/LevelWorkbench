// 3D 视口：只负责 three.js 的显示与交互，不发请求。数据由调用方传入，用户操作通过回调交回。
// 两种内容：落地几何（setLevel，level.js 使用）与阶段一的代理体（setProxies，proxy.js 使用），一个实例只装其中一种。
// 关卡数据 Z 向上、单位米：把 three 的默认上方向改成 Z，three 的世界坐标直接等于关卡坐标。
// glTF 网格是 Y 向上，每个物件 Group 里先套一个绕 X 轴 +90° 的子 Group，(x, y, z)_gltf → (x, -z, y)。
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { TransformControls } from "three/addons/controls/TransformControls.js";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";

THREE.Object3D.DEFAULT_UP.set(0, 0, 1);

export const WEBGL_MISSING = "这个浏览器无法使用 WebGL，关卡视口不可用";

const BACKGROUND = 0x111111;
const CLICK_SLOP = 4;
const PLACE_SIZE = 8;
const SPAWN_DISTANCE = 60;
const VIEW_PITCH = THREE.MathUtils.degToRad(35);
const FOCUS_MARGIN = 1.2;
const FOCUS_POINT_DISTANCE = 15;
const MIN_FOCUS_DISTANCE = 5;
const FOCUS_MS = 400;
const ORBIT_NEAR = 0.1;
const WALK_NEAR = 0.05;
const MIN_FAR = 2000;
const EYE_RATIO = 0.9;
const DEFAULT_EYE = 1.6;
const GROUND_SNAP = 3;
const WALK_SPEED = 5;
const RUN_FACTOR = 3;
const LOOK_SPEED = 0.004;
const PITCH_LIMIT = THREE.MathUtils.degToRad(85);
const EXIT_WALK_DISTANCE = 10;
const MAX_FRAME_SECONDS = 0.1;
const HANDLE_PIXELS = 12;
const POINT_PIXELS = 6;
const MARK_LINE = 3;
const OVERLAY_ORDER = 10;
const DASH = { dashSize: 1, gapSize: 0.6 };
const DEFAULT_SETTINGS = { snap: 1, minBox: 4 };
const AXES = { x: 0, y: 1, z: 2 };
const DOWN = new THREE.Vector3(0, 0, -1);
// 第一人称移动键：[前后, 左右]
const MOVE_KEYS = { KeyW: [1, 0], ArrowUp: [1, 0], KeyS: [-1, 0], ArrowDown: [-1, 0], KeyD: [0, 1], ArrowRight: [0, 1], KeyA: [0, -1], ArrowLeft: [0, -1] };
const COLOR_VARS = { clay: "--level-clay", editable: "--level-editable", context: "--level-context", rest: "--level-rest", changed: "--level-changed" };
// 快速选取时未选中的物件半透明虚化，不写深度，不挡住后面选中的物件。
const FADED_VARS = { fadedContext: "--level-context", fadedRest: "--level-rest" };
const FADED_OPACITY = 0.15;
const BOX_EDGES = [0, 1, 1, 2, 2, 3, 3, 0, 4, 5, 5, 6, 6, 7, 7, 4, 0, 4, 1, 5, 2, 6, 3, 7];
// 格子线框：按状态着色；选中的格子改用 --text-1，并在外面再叠一层略大的不透明线框，看起来更亮。
const CELL_COLOR_VARS = { coarse: "--level-rest", generated: "--ok", active: "--accent" };
const CELL_OPACITY = 0.6;
const CELL_GROW = 0.15;
// 代理体网格里材质名为 zone_<类别>，颜色与图片分区图、图例同源。
const ZONE_PREFIX = "zone_";
const ZONE_VARS = { walkable: "--zone-walk", unreachable: "--zone-unreach", blocked: "--zone-block", water: "--zone-water", vista: "--zone-vista", decor: "--zone-decor", spawn: "--zone-spawn" };
const DEFAULT_FOV = 50;
const MARKER_PIXELS = 7;
const CAMERA_LINE_RATIO = 0.04;

// 颜色从 CSS 变量读，与图例同源。
function cssColor(name) {
  return new THREE.Color(getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#ffffff");
}

function copyBox(box) {
  if (!box?.min || !box?.max)
    return null;
  return { min: [...box.min], max: [...box.max] };
}

function sameBox(a, b) {
  if (!a || !b)
    return a === b;
  return [0, 1, 2].every((axis) => a.min[axis] === b.min[axis] && a.max[axis] === b.max[axis]);
}

function toBox3(box) { return new THREE.Box3(new THREE.Vector3().fromArray(box.min), new THREE.Vector3().fromArray(box.max)); }

function boxCenter(box) { return toBox3(box).getCenter(new THREE.Vector3()); }

function boxRadius(box) { return toBox3(box).getSize(new THREE.Vector3()).length() / 2; }

// 吸附到 step 的整数倍；再按 1e-6 取整，避免 0.1 之类的步长累积浮点误差。
function snapTo(value, step) { return Math.round(Math.round(value / step) * step * 1e6) / 1e6; }

function snapUp(value, step) { return Math.round(Math.ceil(value / step - 1e-9) * step * 1e6) / 1e6; }

function snapDown(value, step) { return Math.round(Math.floor(value / step + 1e-9) * step * 1e6) / 1e6; }

function rowMajor(matrix) { return new THREE.Matrix4().set(...matrix[0], ...matrix[1], ...matrix[2], ...matrix[3]); }

function validMatrix(matrix) { return Array.isArray(matrix) && matrix.length === 4 && matrix.every((row) => Array.isArray(row) && row.length === 4); }

// 一个盒子 12 条边的端点坐标（平铺），供 LineSegments 使用。
function edgePoints(box, grow = 0) {
  const [x0, y0, z0] = box.min.map((value) => value - grow);
  const [x1, y1, z1] = box.max.map((value) => value + grow);
  const corners = [[x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0], [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]];
  return BOX_EDGES.flatMap((index) => corners[index]);
}

function boxEdges(box) {
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.Float32BufferAttribute(edgePoints(box), 3));
  return geometry;
}

function cellKey(cell) { return (cell ?? []).join("_"); }

// 叠加层（选区、手柄、标注）不受剖切影响、画在最上层。
function onTop(object, order = OVERLAY_ORDER) {
  object.renderOrder = order;
  object.frustumCulled = false;
  return object;
}

function overlayLine(color) { return new THREE.LineBasicMaterial({ color, depthTest: false, depthWrite: false, transparent: true }); }

function overlayDashed(color) { return new THREE.LineDashedMaterial({ color, ...DASH, depthTest: false, depthWrite: false, transparent: true }); }

function overlayMesh(color) { return new THREE.MeshBasicMaterial({ color, depthTest: false, depthWrite: false, transparent: true }); }

function boxLines(box, material) {
  const lines = onTop(new THREE.LineSegments(boxEdges(box), material));
  if (material.isLineDashedMaterial)
    lines.computeLineDistances();
  return lines;
}

function segment(from, to, material) { return onTop(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints([from, to]), material)); }

function groupByMesh(records) {
  const groups = new Map();
  for (const record of records) {
    const url = record.data.mesh;
    if (!url)
      continue;
    if (!groups.has(url))
      groups.set(url, []);
    groups.get(url).push(record);
  }
  return groups;
}

function clipPlaneFor(clip) {
  if (!clip?.axis || !(clip.axis in AXES) || !Number.isFinite(clip.value))
    return null;
  // 默认保留坐标小于剖切值的一侧；翻转后保留大于的一侧。three 会裁掉到平面有向距离为负的部分。
  const normal = new THREE.Vector3();
  normal.setComponent(AXES[clip.axis], clip.flip ? 1 : -1);
  return new THREE.Plane(normal, clip.flip ? -clip.value : clip.value);
}

export function createLevelView(host, callbacks = {}) {
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true });
  } catch {
    throw new Error(WEBGL_MISSING);
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setClearColor(BACKGROUND);
  renderer.localClippingEnabled = true;
  const canvas = renderer.domElement;
  canvas.tabIndex = 0;
  canvas.setAttribute("aria-label", "关卡视口");
  host.appendChild(canvas);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(DEFAULT_FOV, 1, ORBIT_NEAR, MIN_FAR);
  camera.up.set(0, 0, 1);
  camera.position.set(0, -SPAWN_DISTANCE * Math.cos(VIEW_PITCH), SPAWN_DISTANCE * Math.sin(VIEW_PITCH));
  const sun = new THREE.DirectionalLight(0xffffff, 2);
  sun.position.set(-0.4, -0.6, 1);
  scene.add(new THREE.HemisphereLight(0xffffff, 0x404040, 2.2), sun);

  // 每种颜色一份共享材质，物件换颜色时只换材质引用。
  const materials = Object.fromEntries(Object.entries(COLOR_VARS).map(([key, name]) => [key, new THREE.MeshStandardMaterial({ color: cssColor(name), roughness: 1, metalness: 0, side: THREE.DoubleSide })]));
  const fadedMaterials = Object.fromEntries(Object.entries(FADED_VARS).map(([key, name]) => [key, new THREE.MeshStandardMaterial({ color: cssColor(name), roughness: 1, metalness: 0, side: THREE.DoubleSide, transparent: true, opacity: FADED_OPACITY, depthWrite: false })]));
  Object.assign(materials, fadedMaterials);
  const faded = new Set(Object.values(fadedMaterials));
  const zoneMaterials = Object.fromEntries(Object.entries(ZONE_VARS).map(([key, name]) => [key, new THREE.MeshStandardMaterial({ color: cssColor(name), roughness: 1, metalness: 0, side: THREE.DoubleSide })]));
  const accent = cssColor("--accent");
  const warn = cssColor("--warn");
  const danger = cssColor("--danger");
  const cellSelected = cssColor("--text-1");
  const cellColors = Object.fromEntries(Object.entries(CELL_COLOR_VARS).map(([key, name]) => [key, cssColor(name)]));
  const cellMaterial = new THREE.LineBasicMaterial({ vertexColors: true, opacity: CELL_OPACITY, depthTest: false, depthWrite: false, transparent: true });
  const lineMaterials = { box: overlayLine(accent), allowed: overlayDashed(accent), picked: overlayLine(accent), hover: overlayLine(cssColor("--text-2")), warnObject: overlayLine(warn), warnBox: overlayDashed(warn), danger: overlayLine(danger), cellSelected: overlayLine(cellSelected) };
  const handleMaterial = overlayMesh(accent);
  const pointMaterial = overlayMesh(danger);
  const markerMaterials = { camera: overlayMesh(cssColor("--text-2")), cameraOn: overlayMesh(accent), spawn: overlayMesh(cssColor("--zone-spawn")) };
  const markerLines = { camera: overlayLine(cssColor("--text-2")), cameraOn: overlayLine(accent) };
  const handleGeometry = new THREE.BoxGeometry(1, 1, 1);
  const pointGeometry = new THREE.SphereGeometry(1, 16, 12);
  const sharedGeometries = new Set([handleGeometry, pointGeometry]);

  const levelRoot = new THREE.Group();
  const overlay = new THREE.Group();
  scene.add(levelRoot, overlay);
  const overlays = {};
  // 需要保持屏幕大小基本恒定的物体（手柄、告警点），userData.pixels 为目标像素大小。
  const scalables = new Set();

  const handles = [];
  for (const axis of [0, 1, 2]) {
    for (const sign of [-1, 1]) {
      const handle = onTop(new THREE.Mesh(handleGeometry, handleMaterial), OVERLAY_ORDER + 1);
      handle.userData = { axis, sign, pixels: HANDLE_PIXELS };
      handle.visible = false;
      handles.push(handle);
      scalables.add(handle);
      overlay.add(handle);
    }
  }
  const moveAnchor = new THREE.Object3D();
  overlay.add(moveAnchor);

  // 自己的指针监听先于两个控制器注册：拖面手柄时可以拦下事件，不让轨道和平移手柄响应。
  const listeners = [["pointerdown", onPointerDown], ["pointermove", onPointerMove], ["pointerup", onPointerUp], ["pointercancel", onPointerCancel], ["pointerleave", onPointerLeave], ["dblclick", onDoubleClick], ["keydown", onKeyDown], ["keyup", onKeyUp], ["blur", onBlur]];
  for (const [type, handler] of listeners)
    canvas.addEventListener(type, handler);

  const transform = new TransformControls(camera, canvas);
  transform.setMode("translate");
  transform.setSpace("world");
  transform.setTranslationSnap(DEFAULT_SETTINGS.snap);
  scene.add(transform.getHelper());

  const orbit = new OrbitControls(camera, canvas);
  orbit.zoomToCursor = true;
  orbit.minDistance = 0.5;

  const loader = new GLTFLoader();
  const meshCache = new Map();
  const raycaster = new THREE.Raycaster();
  const pointer = new THREE.Vector2();
  const keys = new Set();
  const walk = { yaw: 0, pitch: 0 };

  let level = null;
  let settings = DEFAULT_SETTINGS;
  let baseRecords = new Map();
  let extraRecords = new Map();
  let loadedVersion = null;
  let loadToken = 0;
  let framed = false;
  let proxyUrl = null;
  let proxyExtras = null;
  let frameBox = null;
  let shading = "zones";
  let tool = "browse";
  let nav = "orbit";
  let clipPlane = null;
  let layer = null;
  let identities = null;
  let fade = false;
  let changes = null;
  let changeOptions = { applied: false, side: "after", tint: true };
  let box = null;
  let boxEditable = false;
  let picked = null;
  let marks = null;
  let hovered = null;
  let hoverAt = null;
  let press = null;
  let faceDrag = null;
  let moveStart = null;
  let transformDragged = false;
  let look = null;
  let running = false;
  let lastWalkTime = 0;
  let pickables = null;
  let matricesDirty = true;
  let animation = null;
  let active = true;
  let disposed = false;
  let needsRender = true;
  let frameHandle = 0;

  transform.addEventListener("change", invalidate);
  transform.addEventListener("dragging-changed", (event) => {
    orbit.enabled = !event.value && nav === "orbit";
    if (event.value) {
      transformDragged = true;
      moveStart = { anchor: moveAnchor.position.clone(), box: copyBox(box) };
      return;
    }
    if (!moveStart)
      return;
    moveStart = null;
    placeAnchor();
    callbacks.onBoxChange?.(copyBox(box), true);
  });
  transform.addEventListener("objectChange", () => {
    if (!moveStart)
      return;
    const next = copyBox(moveStart.box);
    for (const axis of [0, 1, 2]) {
      const step = snapTo(moveAnchor.position.getComponent(axis) - moveStart.anchor.getComponent(axis), settings.snap);
      next.min[axis] = snapTo(next.min[axis] + step, settings.snap);
      next.max[axis] = snapTo(next.max[axis] + step, settings.snap);
    }
    updateDraggedBox(next);
  });
  orbit.addEventListener("change", invalidate);
  orbit.addEventListener("start", () => { animation = null; });

  const resizeObserver = new ResizeObserver(resize);
  resizeObserver.observe(host);
  resize();

  // ---- 渲染：按需，只有变化或控制器在动时才画 ----
  function invalidate() {
    needsRender = true;
    schedule();
  }

  function schedule() {
    if (!active || disposed || frameHandle)
      return;
    frameHandle = requestAnimationFrame(frame);
  }

  function frame(time) {
    frameHandle = 0;
    let again = false;
    if (animation)
      again = stepAnimation(time);
    if (nav === "walk" && stepWalk(time))
      again = true;
    updateHover();
    if (needsRender)
      draw();
    if (again)
      schedule();
  }

  function draw() {
    needsRender = false;
    updateScreenSizes();
    renderer.render(scene, camera);
  }

  function resize() {
    const width = host.clientWidth;
    const height = host.clientHeight;
    if (!width || !height)
      return;
    renderer.setSize(width, height);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    invalidate();
  }

  function updateScreenSizes() {
    const perPixel = 2 * Math.tan(THREE.MathUtils.degToRad(camera.fov) / 2) / (canvas.clientHeight || 1);
    for (const object of scalables) {
      if (object.visible)
        object.scale.setScalar(Math.max(camera.position.distanceTo(object.position), 0.01) * perPixel * object.userData.pixels);
    }
  }

  // ---- 物件 ----
  function createRecord(data) {
    const group = new THREE.Group();
    group.matrixAutoUpdate = false;
    if (validMatrix(data.matrix))
      group.matrix.copy(rowMajor(data.matrix));
    const upright = new THREE.Group();
    upright.rotation.x = Math.PI / 2;
    group.add(upright);
    levelRoot.add(group);
    matricesDirty = true;
    return { data, group, upright, meshes: [], material: materials.clay, removed: false };
  }

  function removeRecord(record) {
    record.removed = true;
    levelRoot.remove(record.group);
  }

  // 同一个网格 url 只加载一次，之后 clone() 共用几何。
  function loadMesh(url) {
    if (!meshCache.has(url))
      meshCache.set(url, loader.loadAsync(url).then((gltf) => gltf.scene).catch((error) => {
        meshCache.delete(url);
        throw error;
      }));
    return meshCache.get(url);
  }

  function attachMesh(record, source) {
    if (record.removed || disposed)
      return;
    const copy = source.clone();
    copy.traverse((child) => {
      if (!child.isMesh)
        return;
      child.material = record.material;
      child.userData.levelRecord = record;
      record.meshes.push(child);
    });
    record.upright.add(copy);
    pickables = null;
    matricesDirty = true;
    invalidate();
  }

  function allRecords() { return [...baseRecords.values(), ...extraRecords.values()]; }

  function aabbOf(id) { return extraRecords.get(id)?.data.aabb ?? baseRecords.get(id)?.data.aabb ?? null; }

  function setLevel(next) {
    level = next;
    settings = { ...DEFAULT_SETTINGS, ...(next.settings ?? {}) };
    if (!(settings.snap > 0))
      settings.snap = DEFAULT_SETTINGS.snap;
    transform.setTranslationSnap(settings.snap);
    if (next.version != null && next.version === loadedVersion)
      return;
    loadedVersion = next.version;
    const token = ++loadToken;
    const pending = [];
    const updated = new Map();
    for (const data of next.objects ?? []) {
      let record = baseRecords.get(data.id);
      if (record && record.data.mesh === data.mesh && record.meshes.length) {
        record.data = data;
        record.group.matrix.copy(rowMajor(data.matrix));
        record.group.matrixWorldNeedsUpdate = true;
      } else {
        record = createRecord(data);
        pending.push(record);
      }
      updated.set(data.id, record);
    }
    for (const [id, record] of baseRecords) {
      if (record !== updated.get(id))
        removeRecord(record);
    }
    baseRecords = updated;
    matricesDirty = true;
    pickables = null;
    const byUrl = groupByMesh(pending);
    let done = 0;
    let failed = 0;
    const report = () => {
      if (token === loadToken)
        callbacks.onProgress?.(done, byUrl.size, failed);
    };
    report();
    for (const [url, records] of byUrl) {
      loadMesh(url)
        .then((source) => records.forEach((record) => attachMesh(record, source)), () => { failed += 1; })
        .finally(() => {
          done += 1;
          report();
        });
    }
    fitFar(next.bounds);
    if (!framed)
      frameLevel();
    framed = true;
    refreshScene();
    refreshPicked();
    setMarks(marks);
  }

  function fitFar(bounds) {
    const size = bounds ? toBox3(bounds).getSize(new THREE.Vector3()).length() : 0;
    camera.far = Math.max(MIN_FAR, size * 4);
    camera.updateProjectionMatrix();
    orbit.maxDistance = camera.far / 2;
  }

  // ---- 代理体（阶段一）----
  // 一个 GLB 装全部代理体（世界坐标、Y 向上）：顶层节点的 userData.owner 是形体或实例 ID，没有 owner 的是出生点、瀑布等标记物。
  function setProxies(next) {
    if ((next?.url ?? null) === proxyUrl)
      return;
    proxyUrl = next?.url ?? null;
    const token = ++loadToken;
    for (const record of baseRecords.values())
      removeRecord(record);
    baseRecords = new Map();
    if (proxyExtras)
      levelRoot.remove(proxyExtras);
    proxyExtras = null;
    frameBox = null;
    pickables = null;
    if (!next) {
      refreshScene();
      refreshPicked();
      return;
    }
    level = { characterHeight: next.characterHeight, spawn: next.spawn, bounds: next.bounds, objects: [] };
    fitFar(next.bounds);
    callbacks.onProgress?.(0, 1, 0);
    loader.loadAsync(next.url).then((gltf) => {
      if (token !== loadToken || disposed)
        return;
      attachProxies(gltf.scene, next.owners ?? []);
      callbacks.onProgress?.(1, 1, 0);
    }, () => {
      if (token === loadToken)
        callbacks.onProgress?.(1, 1, 1);
    });
  }

  function attachProxies(source, owners) {
    const ownerData = new Map(owners.map((owner) => [owner.id, owner]));
    proxyExtras = new THREE.Group();
    proxyExtras.rotation.x = Math.PI / 2;
    levelRoot.add(proxyExtras);
    const union = new THREE.Box3();
    for (const node of [...source.children]) {
      const data = ownerData.get(node.userData.owner);
      if (!data) {
        proxyExtras.add(node);
        node.traverse((child) => {
          if (child.isMesh)
            child.material = zoneMaterials[zoneOf(child)] ?? materials.clay;
        });
        continue;
      }
      if (!baseRecords.has(data.id)) {
        baseRecords.set(data.id, { ...createRecord(data), zoned: true });
        if (data.kind !== "terrain" && data.nav !== "vista" && data.aabb)
          union.union(toBox3(data.aabb));
      }
      const record = baseRecords.get(data.id);
      record.upright.add(node);
      node.traverse((child) => {
        if (!child.isMesh)
          return;
        child.userData.levelRecord = record;
        child.userData.zone = zoneOf(child);
        record.meshes.push(child);
      });
    }
    if (!union.isEmpty())
      frameBox = { min: union.min.toArray(), max: union.max.toArray() };
    matricesDirty = true;
    if (!framed)
      frameAll();
    framed = true;
    refreshScene();
    refreshPicked();
  }

  function zoneOf(mesh) {
    const name = mesh.material?.name ?? "";
    return name.startsWith(ZONE_PREFIX) ? name.slice(ZONE_PREFIX.length) : null;
  }

  function applyZones(record) {
    record.material = null;
    for (const mesh of record.meshes)
      mesh.material = zoneMaterials[mesh.userData.zone] ?? materials.clay;
  }

  function setShading(next) {
    shading = next === "clay" ? "clay" : "zones";
    refreshScene();
  }

  // 首次载入取景：有出生点时对准出生点；否则框住全部物件。
  function frameLevel() {
    if (Array.isArray(level.spawn)) {
      aim(new THREE.Vector3().fromArray(level.spawn), SPAWN_DISTANCE);
      return;
    }
    const union = new THREE.Box3();
    for (const data of level.objects ?? []) {
      if (data.aabb)
        union.union(toBox3(data.aabb));
    }
    if (union.isEmpty() && level.bounds)
      union.copy(toBox3(level.bounds));
    if (union.isEmpty())
      return;
    const sphere = union.getBoundingSphere(new THREE.Sphere());
    aim(sphere.center, fitDistance(sphere.radius));
  }

  function aim(target, distance) {
    orbit.target.copy(target);
    camera.position.copy(target).add(new THREE.Vector3(0, -Math.cos(VIEW_PITCH), Math.sin(VIEW_PITCH)).multiplyScalar(distance));
    orbit.update();
    invalidate();
  }

  function fitDistance(radius) { return Math.max(radius / Math.sin(THREE.MathUtils.degToRad(camera.fov) / 2) * FOCUS_MARGIN, MIN_FOCUS_DISTANCE); }

  // 对比时：基线是 level.objects；未接受时“修改后”= 基线换上各项的 after，已接受时“修改前”= 基线换回各项的 before。
  function rebuildExtras(next, applied) {
    for (const record of extraRecords.values())
      removeRecord(record);
    extraRecords = new Map();
    const side = applied ? "before" : "after";
    for (const change of next ?? []) {
      if (change?.[side])
        extraRecords.set(change.id, createRecord(change[side]));
    }
    for (const [url, records] of groupByMesh(extraRecords.values()))
      loadMesh(url).then((source) => records.forEach((record) => attachMesh(record, source)), () => {});
  }

  // 当前显示的物件，值为是否属于本次改动。
  function shownRecords() {
    const changedIds = new Set((changes ?? []).map((change) => change.id));
    const extraSide = changeOptions.applied ? "before" : "after";
    const onExtraSide = Boolean(changes) && changeOptions.side === extraSide;
    const shown = new Map();
    for (const record of baseRecords.values()) {
      const changed = changedIds.has(record.data.id);
      if (!(onExtraSide && changed))
        shown.set(record, changed);
    }
    if (onExtraSide) {
      for (const record of extraRecords.values())
        shown.set(record, true);
    }
    return shown;
  }

  function inLayer(data) {
    if (!layer || !data.aabb)
      return true;
    return data.aabb.max[2] > layer.min && data.aabb.min[2] < layer.max;
  }

  function materialFor(id, changed) {
    if (changed && changeOptions.tint)
      return materials.changed;
    if (!identities)
      return materials.clay;
    const identity = identities[id];
    if (identity === "editable")
      return materials.editable;
    if (fade)
      return identity === "context" ? materials.fadedContext : materials.fadedRest;
    if (identity === "context")
      return materials.context;
    return materials.rest;
  }

  function applyMaterial(record, material) {
    if (record.material === material)
      return;
    record.material = material;
    for (const mesh of record.meshes)
      mesh.material = material;
  }

  function refreshScene() {
    const shown = shownRecords();
    for (const record of allRecords()) {
      record.group.visible = shown.has(record) && inLayer(record.data);
      if (record.zoned && shading === "zones")
        applyZones(record);
      else
        applyMaterial(record, materialFor(record.data.id, shown.get(record)));
      record.faded = faded.has(record.material);
    }
    pickables = null;
    if (hovered && (hovered.removed || !hovered.group.visible))
      setHovered(null);
    invalidate();
  }

  // ---- 射线：跳过隐藏的物件和被剖切面切掉的命中点 ----
  function pickableMeshes() {
    if (!pickables)
      pickables = allRecords().filter((record) => record.group.visible).flatMap((record) => record.meshes);
    return pickables;
  }

  function setPointer(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    pointer.set((clientX - rect.left) / rect.width * 2 - 1, -(clientY - rect.top) / rect.height * 2 + 1);
    camera.updateMatrixWorld();
    raycaster.setFromCamera(pointer, camera);
    raycaster.far = Infinity;
  }

  // preferSolid：虚化的物件不挡拾取，先取射线上第一个未虚化的物件，没有时才取虚化的。
  function hitLevel(preferSolid = false) {
    if (matricesDirty) {
      scene.updateMatrixWorld();
      matricesDirty = false;
    }
    let fallback = null;
    for (const hit of raycaster.intersectObjects(pickableMeshes(), false)) {
      if (clipPlane && clipPlane.distanceToPoint(hit.point) < 0)
        continue;
      const found = { point: hit.point.clone(), record: hit.object.userData.levelRecord };
      if (!preferSolid || !found.record.faded)
        return found;
      fallback ??= found;
    }
    return fallback;
  }

  function castDown(origin, far) {
    raycaster.set(origin, DOWN);
    raycaster.far = far;
    const hit = hitLevel();
    raycaster.far = Infinity;
    return hit;
  }

  function hitHandle() {
    if (!boxEditable)
      return null;
    updateScreenSizes();
    overlay.updateMatrixWorld();
    return raycaster.intersectObjects(handles, false).find((hit) => hit.object.visible)?.object ?? null;
  }

  // ---- 指针 ----
  function onPointerDown(event) {
    canvas.focus({ preventScroll: true });
    press = { x: event.clientX, y: event.clientY, button: event.button };
    transformDragged = false;
    if (event.button !== 0)
      return;
    setPointer(event.clientX, event.clientY);
    const handle = hitHandle();
    if (handle && startFaceDrag(handle, event)) {
      event.stopImmediatePropagation();
      return;
    }
    if (nav !== "walk")
      return;
    look = { x: event.clientX, y: event.clientY, yaw: walk.yaw, pitch: walk.pitch };
    canvas.setPointerCapture(event.pointerId);
  }

  function onPointerMove(event) {
    if (faceDrag) {
      dragFace(event);
      return;
    }
    if (look && !transform.dragging)
      turn(event);
    if (event.buttons)
      return;
    hoverAt = { x: event.clientX, y: event.clientY };
    schedule();
  }

  function onPointerUp(event) {
    if (faceDrag) {
      endFaceDrag();
      return;
    }
    look = null;
    const start = press;
    press = null;
    if (!start || start.button !== 0 || event.button !== 0)
      return;
    if (Math.hypot(event.clientX - start.x, event.clientY - start.y) >= CLICK_SLOP || transformDragged || transform.dragging)
      return;
    handleClick(event);
  }

  function onPointerCancel() {
    if (faceDrag)
      endFaceDrag();
    look = null;
    press = null;
  }

  function onPointerLeave() {
    hoverAt = null;
    setHovered(null);
  }

  // 选取工具：单击物件加选或去掉；Shift+单击表面在该处放置（或重放）选框。
  function handleClick(event) {
    setPointer(event.clientX, event.clientY);
    const hit = hitLevel(nav !== "walk" && tool === "select");
    if (nav === "walk") {
      if (hit)
        teleport(hit.point);
      return;
    }
    if (!hit)
      return;
    if (tool === "inspect") {
      callbacks.onPick?.(hit.record.data.id);
      return;
    }
    if (tool === "cell") {
      callbacks.onCell?.(hit.record.data.id);
      return;
    }
    if (tool !== "select")
      return;
    if (event.shiftKey)
      placeBox(hit.point);
    else
      callbacks.onSelect?.(hit.record.data.id);
  }

  function onDoubleClick(event) {
    if (nav !== "orbit")
      return;
    setPointer(event.clientX, event.clientY);
    const hit = hitLevel();
    if (hit)
      animateTo(hit.point, camera.position.clone());
  }

  // 悬停：每帧最多一次射线，拖动中不做。
  function updateHover() {
    if (!hoverAt)
      return;
    const at = hoverAt;
    hoverAt = null;
    if (faceDrag || look || transform.dragging)
      return;
    setPointer(at.x, at.y);
    const overHandle = Boolean(hitHandle());
    canvas.style.cursor = overHandle ? "grab" : baseCursor();
    if (overHandle) {
      setHovered(null);
      return;
    }
    setHovered(hitLevel(tool === "select")?.record ?? null);
  }

  function baseCursor() {
    if (nav === "walk" || tool === "browse" || tool === "inspect")
      return "";
    return "crosshair";
  }

  function setHovered(record) {
    if (record === hovered)
      return;
    hovered = record;
    replaceOverlay("hover", record?.data.aabb ? boxLines(record.data.aabb, lineMaterials.hover) : null);
    callbacks.onHover?.(record ? record.data : null);
  }

  // ---- 选框 box：没有边长上限，只保证不小于 minBox ----
  function atLeast(value, low) { return value < low ? snapUp(low, settings.snap) : value; }

  function atMost(value, high) { return value > high ? snapDown(high, settings.snap) : value; }

  function placeBox(point) {
    const next = { min: [0, 0, 0], max: [0, 0, 0] };
    for (const axis of [0, 1, 2]) {
      const size = atLeast(snapTo(PLACE_SIZE, settings.snap), settings.minBox);
      next.min[axis] = snapTo(point.getComponent(axis) - size / 2, settings.snap);
      next.max[axis] = snapTo(next.min[axis] + size, settings.snap);
    }
    box = next;
    boxEditable = true;
    refreshBox();
    callbacks.onBoxChange?.(copyBox(box), true);
  }

  function setBox(next, options = {}) {
    box = copyBox(next);
    boxEditable = Boolean(box) && Boolean(options.editable);
    refreshBox();
  }

  function refreshBox() {
    replaceOverlay("box", box ? boxLines(box, lineMaterials.box) : null);
    for (const handle of handles) {
      handle.visible = boxEditable;
      if (!box)
        continue;
      const { axis, sign } = handle.userData;
      const position = boxCenter(box);
      position.setComponent(axis, sign > 0 ? box.max[axis] : box.min[axis]);
      handle.position.copy(position);
    }
    if (!boxEditable) {
      transform.detach();
      canvas.style.cursor = baseCursor();
      return;
    }
    if (!transform.dragging)
      placeAnchor();
    transform.attach(moveAnchor);
  }

  // 平移手柄放在中心附近的吸附格点上，配合 setTranslationSnap 让移动量总是 snap 的整数倍。
  function placeAnchor() {
    if (!box)
      return;
    for (const axis of [0, 1, 2])
      moveAnchor.position.setComponent(axis, box.min[axis] + snapTo((box.max[axis] - box.min[axis]) / 2, settings.snap));
  }

  function updateDraggedBox(next) {
    if (sameBox(next, box))
      return;
    box = next;
    refreshBox();
    callbacks.onBoxChange?.(copyBox(box), false);
  }

  // 鼠标射线与“过 origin、沿 direction 的直线”的最近点，返回它在直线上的参数；视线与直线平行时返回 null。
  function rayToAxis(origin, direction) {
    const ray = raycaster.ray;
    const offset = origin.clone().sub(ray.origin);
    const cosine = direction.dot(ray.direction);
    const denominator = 1 - cosine * cosine;
    if (denominator < 1e-4)
      return null;
    return (cosine * ray.direction.dot(offset) - direction.dot(offset)) / denominator;
  }

  function startFaceDrag(handle, event) {
    const { axis, sign } = handle.userData;
    const direction = new THREE.Vector3();
    direction.setComponent(axis, 1);
    const origin = handle.position.clone();
    const start = rayToAxis(origin, direction);
    if (start === null)
      return false;
    faceDrag = { axis, sign, origin, direction, start, box: copyBox(box) };
    orbit.enabled = false;
    canvas.setPointerCapture(event.pointerId);
    canvas.style.cursor = "grabbing";
    return true;
  }

  function dragFace(event) {
    setPointer(event.clientX, event.clientY);
    const along = rayToAxis(faceDrag.origin, faceDrag.direction);
    if (along === null)
      return;
    const { axis, sign } = faceDrag;
    const next = copyBox(faceDrag.box);
    const low = next.min[axis];
    const high = next.max[axis];
    const delta = along - faceDrag.start;
    if (sign > 0)
      next.max[axis] = atLeast(snapTo(high + delta, settings.snap), low + settings.minBox);
    else
      next.min[axis] = atMost(snapTo(low + delta, settings.snap), high - settings.minBox);
    updateDraggedBox(next);
  }

  function endFaceDrag() {
    faceDrag = null;
    press = null;
    orbit.enabled = nav === "orbit";
    canvas.style.cursor = baseCursor();
    callbacks.onBoxChange?.(copyBox(box), true);
  }

  // ---- 叠加层 ----
  function replaceOverlay(key, object) {
    const old = overlays[key];
    if (old) {
      overlay.remove(old);
      old.traverse((child) => {
        scalables.delete(child);
        if (child.geometry && !sharedGeometries.has(child.geometry))
          child.geometry.dispose();
      });
    }
    overlays[key] = object ?? null;
    if (object)
      overlay.add(object);
    invalidate();
  }

  // 允许范围：虚线框，只显示不可拖。
  function setAllowed(next) {
    const allowed = copyBox(next);
    replaceOverlay("allowed", allowed ? boxLines(allowed, lineMaterials.allowed) : null);
  }

  function setPicked(id) {
    picked = id ?? null;
    refreshPicked();
  }

  function refreshPicked() {
    const aabb = picked ? aabbOf(picked) : null;
    replaceOverlay("picked", aabb ? boxLines(aabb, lineMaterials.picked) : null);
  }

  function setMarks(next) {
    marks = next ?? null;
    if (!marks) {
      replaceOverlay("marks", null);
      return;
    }
    const group = new THREE.Group();
    for (const point of marks.points ?? []) {
      if (!Array.isArray(point?.at))
        continue;
      const at = new THREE.Vector3().fromArray(point.at);
      const ball = onTop(new THREE.Mesh(pointGeometry, pointMaterial), OVERLAY_ORDER + 1);
      ball.position.copy(at);
      ball.userData.pixels = POINT_PIXELS;
      scalables.add(ball);
      group.add(ball);
      const direction = Array.isArray(point.to) ? new THREE.Vector3().fromArray(point.to) : null;
      if (direction && direction.lengthSq() > 0)
        group.add(segment(at, at.clone().addScaledVector(direction.normalize(), MARK_LINE), lineMaterials.danger));
    }
    for (const lock of marks.locks ?? []) {
      if (lock.allowed)
        group.add(boxLines(lock.allowed, lock.status === "review" ? lineMaterials.warnBox : lineMaterials.danger));
    }
    for (const id of marks.objects ?? []) {
      const aabb = aabbOf(id);
      if (aabb)
        group.add(boxLines(aabb, lineMaterials.warnObject));
    }
    for (const extra of marks.boxes ?? []) {
      if (extra?.min && extra?.max)
        group.add(boxLines(extra, lineMaterials.warnBox));
    }
    replaceOverlay("marks", group);
  }

  // 格子线框：所有格子合并成一个 LineSegments（逐顶点着色），选中的再合并成一个略大的叠加层。
  // 不受剖切与分层影响（线框材质不设裁剪面，也不按层过滤）。
  function setCells(next, selectedKeys) {
    if (!next?.length) {
      replaceOverlay("cells", null);
      return;
    }
    const selected = new Set(selectedKeys ?? []);
    const positions = [];
    const colors = [];
    const chosen = [];
    for (const cell of next) {
      if (!cell?.box?.min || !cell?.box?.max)
        continue;
      const isSelected = selected.has(cellKey(cell.cell));
      const color = isSelected ? cellSelected : cellColors[cell.status] ?? cellColors.coarse;
      positions.push(...edgePoints(cell.box));
      for (let index = 0; index < BOX_EDGES.length; index += 1)
        colors.push(color.r, color.g, color.b);
      if (isSelected)
        chosen.push(...edgePoints(cell.box, CELL_GROW));
    }
    if (!positions.length) {
      replaceOverlay("cells", null);
      return;
    }
    const group = new THREE.Group();
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.Float32BufferAttribute(positions, 3));
    geometry.setAttribute("color", new THREE.Float32BufferAttribute(colors, 3));
    group.add(onTop(new THREE.LineSegments(geometry, cellMaterial), OVERLAY_ORDER - 1));
    if (chosen.length) {
      const outline = new THREE.BufferGeometry();
      outline.setAttribute("position", new THREE.Float32BufferAttribute(chosen, 3));
      group.add(onTop(new THREE.LineSegments(outline, lineMaterials.cellSelected), OVERLAY_ORDER - 1));
    }
    replaceOverlay("cells", group);
  }

  // 机位与出生点标记：屏幕大小恒定的小球，机位另画一段指向目标的线；当前机位用强调色。
  function setMarkers(next) {
    const cameras = next?.cameras ?? [];
    if (!cameras.length && !Array.isArray(next?.spawn)) {
      replaceOverlay("markers", null);
      return;
    }
    const group = new THREE.Group();
    const reach = level?.bounds ? boxRadius(level.bounds) * CAMERA_LINE_RATIO : MARK_LINE;
    const ball = (point, material) => {
      const mesh = onTop(new THREE.Mesh(pointGeometry, material), OVERLAY_ORDER + 1);
      mesh.position.copy(point);
      mesh.userData.pixels = MARKER_PIXELS;
      scalables.add(mesh);
      group.add(mesh);
    };
    for (const item of cameras) {
      if (!Array.isArray(item?.position) || !Array.isArray(item?.target))
        continue;
      const key = item.id === next.active ? "cameraOn" : "camera";
      const at = new THREE.Vector3().fromArray(item.position);
      const toward = new THREE.Vector3().fromArray(item.target).sub(at);
      ball(at, markerMaterials[key]);
      if (toward.lengthSq() > 0)
        group.add(segment(at, at.clone().addScaledVector(toward.clone().normalize(), Math.min(reach, toward.length())), markerLines[key]));
    }
    if (Array.isArray(next.spawn))
      ball(new THREE.Vector3().fromArray(next.spawn), markerMaterials.spawn);
    replaceOverlay("markers", group);
  }

  // ---- 镜头 ----
  function setFov(vertical) {
    camera.fov = vertical;
    camera.updateProjectionMatrix();
    invalidate();
  }

  function leaveWalk() {
    if (nav !== "walk")
      return;
    setNav("orbit");
    callbacks.onNav?.("orbit");
  }

  // 飞到一个机位的位置与朝向；fovDeg 是水平视场角（与出图一致），按视口宽高比换成垂直视场角。
  function flyTo(position, target, fovDeg) {
    if (!Array.isArray(position) || !Array.isArray(target))
      return;
    leaveWalk();
    if (fovDeg > 0)
      setFov(THREE.MathUtils.radToDeg(2 * Math.atan(Math.tan(THREE.MathUtils.degToRad(fovDeg) / 2) / (camera.aspect || 1))));
    animateTo(new THREE.Vector3().fromArray(target), new THREE.Vector3().fromArray(position));
  }

  // 回到全景：恢复默认视场角，框住全部近景与中景形体（没有时按落地几何的取景）。
  function frameAll() {
    leaveWalk();
    setFov(DEFAULT_FOV);
    if (!frameBox) {
      if (level)
        frameLevel();
      return;
    }
    const center = boxCenter(frameBox);
    animation = null;
    aim(center, fitDistance(boxRadius(frameBox)));
  }

  function animateTo(target, position) {
    animation = { start: performance.now(), fromTarget: orbit.target.clone(), toTarget: target.clone(), fromPosition: camera.position.clone(), toPosition: position.clone() };
    schedule();
  }

  function stepAnimation(time) {
    const progress = Math.min(Math.max((time - animation.start) / FOCUS_MS, 0), 1);
    const eased = 1 - (1 - progress) ** 3;
    orbit.target.lerpVectors(animation.fromTarget, animation.toTarget, eased);
    camera.position.lerpVectors(animation.fromPosition, animation.toPosition, eased);
    orbit.update();
    needsRender = true;
    if (progress < 1)
      return true;
    animation = null;
    return false;
  }

  function focusOn(center, distance) {
    if (nav === "walk") {
      setNav("orbit");
      callbacks.onNav?.("orbit");
    }
    const direction = camera.position.clone().sub(orbit.target);
    if (direction.lengthSq() < 1e-6)
      direction.set(0, -Math.cos(VIEW_PITCH), Math.sin(VIEW_PITCH));
    animateTo(center, center.clone().addScaledVector(direction.normalize(), distance));
  }

  function focusBox(target) {
    if (!target?.min || !target?.max)
      return;
    focusOn(boxCenter(target), fitDistance(boxRadius(target)));
  }

  function focusPoint(point) {
    if (!Array.isArray(point))
      return;
    focusOn(new THREE.Vector3().fromArray(point), FOCUS_POINT_DISTANCE);
  }

  // ---- 第一人称 ----
  function eyeHeight() {
    if (level?.characterHeight > 0)
      return level.characterHeight * EYE_RATIO;
    return DEFAULT_EYE;
  }

  function applyLook() {
    const direction = new THREE.Vector3(Math.cos(walk.pitch) * Math.cos(walk.yaw), Math.cos(walk.pitch) * Math.sin(walk.yaw), Math.sin(walk.pitch));
    camera.lookAt(camera.position.clone().add(direction));
    invalidate();
  }

  function enterWalk() {
    orbit.enabled = false;
    animation = null;
    const ground = castDown(orbit.target.clone().add(new THREE.Vector3(0, 0, 0.5)), Infinity);
    if (ground)
      camera.position.copy(ground.point).add(new THREE.Vector3(0, 0, eyeHeight()));
    const direction = camera.getWorldDirection(new THREE.Vector3());
    walk.yaw = Math.atan2(direction.y, direction.x);
    walk.pitch = 0;
    camera.near = WALK_NEAR;
    camera.updateProjectionMatrix();
    canvas.style.cursor = baseCursor();
    applyLook();
  }

  function exitWalk() {
    keys.clear();
    look = null;
    const direction = camera.getWorldDirection(new THREE.Vector3());
    orbit.target.copy(camera.position).addScaledVector(direction, EXIT_WALK_DISTANCE);
    camera.near = ORBIT_NEAR;
    camera.updateProjectionMatrix();
    orbit.enabled = true;
    orbit.update();
    canvas.style.cursor = baseCursor();
    invalidate();
  }

  function turn(event) {
    walk.yaw = look.yaw - (event.clientX - look.x) * LOOK_SPEED;
    walk.pitch = THREE.MathUtils.clamp(look.pitch - (event.clientY - look.y) * LOOK_SPEED, -PITCH_LIMIT, PITCH_LIMIT);
    applyLook();
  }

  // 脚下 GROUND_SNAP 米内有表面就贴上去，否则保持高度。
  function followGround() {
    const hit = castDown(camera.position.clone(), eyeHeight() + GROUND_SNAP);
    if (hit)
      camera.position.z = hit.point.z + eyeHeight();
  }

  function teleport(point) {
    camera.position.set(point.x, point.y, point.z + eyeHeight());
    followGround();
    applyLook();
  }

  function stepWalk(time) {
    let forward = 0;
    let strafe = 0;
    for (const code of keys) {
      forward += MOVE_KEYS[code]?.[0] ?? 0;
      strafe += MOVE_KEYS[code]?.[1] ?? 0;
    }
    const move = new THREE.Vector3(Math.cos(walk.yaw), Math.sin(walk.yaw), 0).multiplyScalar(forward).add(new THREE.Vector3(Math.sin(walk.yaw), -Math.cos(walk.yaw), 0).multiplyScalar(strafe));
    if (move.lengthSq() === 0) {
      lastWalkTime = 0;
      return keys.size > 0;
    }
    const seconds = lastWalkTime ? Math.min((time - lastWalkTime) / 1000, MAX_FRAME_SECONDS) : 1 / 60;
    lastWalkTime = time;
    camera.position.addScaledVector(move.normalize(), WALK_SPEED * (running ? RUN_FACTOR : 1) * seconds);
    followGround();
    applyLook();
    return true;
  }

  // 只有画布有焦点时才响应键盘（监听挂在画布上）。
  function onKeyDown(event) {
    if (nav !== "walk")
      return;
    if (event.key === "Escape") {
      // 标记已处理：关卡面板的 Esc（清除选取）不再响应这一次。
      event.preventDefault();
      setNav("orbit");
      callbacks.onNav?.("orbit");
      return;
    }
    running = event.shiftKey;
    if (!MOVE_KEYS[event.code] || event.ctrlKey || event.altKey || event.metaKey)
      return;
    event.preventDefault();
    keys.add(event.code);
    schedule();
  }

  function onKeyUp(event) {
    running = event.shiftKey;
    keys.delete(event.code);
  }

  function onBlur() {
    keys.clear();
    running = false;
  }

  // ---- 对外接口 ----
  function setTool(next) {
    tool = next;
    canvas.style.cursor = baseCursor();
  }

  function setNav(next) {
    if (next === nav)
      return;
    nav = next;
    if (nav === "walk")
      enterWalk();
    else
      exitWalk();
  }

  function setClip(clip) {
    clipPlane = clipPlaneFor(clip);
    for (const material of [...Object.values(materials), ...Object.values(zoneMaterials)]) {
      // 只有剖切从无到有（或反过来）才需要重编着色器；平面移动不需要。
      if (Boolean(material.clippingPlanes) !== Boolean(clipPlane))
        material.needsUpdate = true;
      material.clippingPlanes = clipPlane ? [clipPlane] : null;
    }
    invalidate();
  }

  function setLayer(next) {
    layer = Number.isFinite(next?.min) && Number.isFinite(next?.max) ? next : null;
    refreshScene();
  }

  // fade：未标为可改的物件半透明虚化（快速选取时使用）。
  function setIdentities(next, options = {}) {
    identities = next ?? null;
    fade = Boolean(identities) && Boolean(options.fade);
    refreshScene();
  }

  function setChanges(next, options = {}) {
    const applied = Boolean(options.applied);
    if (next !== changes || applied !== changeOptions.applied)
      rebuildExtras(next, applied);
    changes = next ?? null;
    changeOptions = { applied, side: options.side ?? "after", tint: options.tint ?? true };
    refreshScene();
    refreshPicked();
  }

  function setActive(value) {
    active = Boolean(value) && !disposed;
    if (active) {
      invalidate();
      return;
    }
    cancelAnimationFrame(frameHandle);
    frameHandle = 0;
    keys.clear();
  }

  function dispose() {
    disposed = true;
    setActive(false);
    resizeObserver.disconnect();
    for (const [type, handler] of listeners)
      canvas.removeEventListener(type, handler);
    transform.dispose();
    orbit.dispose();
    renderer.dispose();
    canvas.remove();
  }

  function viewpoint() {
    const eye = camera.position.clone();
    const target = eye.clone().add(camera.getWorldDirection(new THREE.Vector3()));
    return { eye: eye.toArray(), target: target.toArray(), right: new THREE.Vector3(1, 0, 0).applyQuaternion(camera.quaternion).toArray() };
  }

  return { setLevel, setProxies, setShading, setMarkers, setTool, setNav, setClip, setLayer, setIdentities, setBox, setAllowed, setPicked, setChanges, setMarks, setCells, focusBox, focusPoint, flyTo, frameAll, setActive, dispose, viewpoint };
}
