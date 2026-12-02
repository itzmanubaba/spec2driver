const $ = (id) => document.getElementById(id);

const state = {
  chips: [],
  chip: null,
  filter: "all",
  files: {},
  extraFiles: {},
  bus: null,
  registers: [],
  regByName: new Map(),
  selectedReg: null,
  fieldValues: new Map(),
  sourcePages: [],
  page: 1,
  pageCount: 0,
  zoom: "fit",
  file: "src/regs.rs",
  editingIr: false,
  busy: false,
  stageRows: new Map(),
  staged: null,
  catalogLoaded: false,
  simRunning: true,
  simTick: 0,
  simTxCount: 0,
  simWave: [],
  simTimer: null,
};

const PIPE_ORDER = ["intake", "triage", "extract", "codegen", "verify", "done"];

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

async function api(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || response.status + " " + response.statusText);
  return body;
}

function usd(value, digits) {
  return "$" + Number(value || 0).toFixed(digits === undefined ? 4 : digits);
}

function hexPad(value, widthBits) {
  const digits = Math.max(2, Math.ceil((widthBits || 8) / 4));
  return "0x" + (value >>> 0).toString(16).toUpperCase().padStart(digits, "0");
}

function binPad(value, widthBits) {
  const raw = (value >>> 0).toString(2).padStart(widthBits || 8, "0");
  const groups = [];
  for (let i = 0; i < raw.length; i += 4) groups.push(raw.slice(i, i + 4));
  return "0b" + groups.join("_");
}

function resetPipelineBoard(caption, pillText, pillClass) {
  $("pipe-caption").textContent = caption || "Ready — upload any sensor or actuator PDF datasheet to watch each stage run live";
  const pill = $("pipe-chip-pill");
  pill.textContent = pillText || "idle";
  pill.className = "pill" + (pillClass ? " " + pillClass : "");
  for (const step of $("pipe-track").querySelectorAll(".pipe-step")) {
    step.classList.remove("active", "done", "heal", "fail");
  }
  for (const arrow of $("pipe-track").querySelectorAll(".pipe-arrow")) {
    arrow.classList.remove("active", "done");
  }
  $("pipe-meta-intake").textContent = "Pre-flight <=195K tokens";
  $("pipe-meta-triage").textContent = "Drop non-register pages";
  $("pipe-meta-extract").textContent = "Schema-validated JSON";
  $("pipe-meta-codegen").textContent = "Deterministic #![no_std]";
  $("pipe-meta-verify").textContent = "Cargo + bus simulation";
  $("pipe-meta-done").textContent = "Ready to compile & deploy";
  $("pipe-heal-tag").textContent = "1a · 1b · 2";

  const lpPill = $("lp-status-pill");
  if (lpPill) {
    lpPill.textContent = pillText || "idle";
    lpPill.className = "pill" + (pillClass ? " " + pillClass : "");
    for (const card of $("live-pipeline-view").querySelectorAll(".lp-card")) {
      card.classList.remove("active", "done", "heal", "fail");
    }
    for (const flow of $("live-pipeline-view").querySelectorAll(".lp-flow")) {
      flow.classList.remove("active", "done");
    }
    $("lp-stat-intake").textContent = "Waiting for datasheet";
    $("lp-stat-triage").textContent = "Drops 50%+ irrelevant pages";
    $("lp-stat-extract").textContent = "Byte-identical cached prefix";
    $("lp-stat-codegen").textContent = "0 LLM tokens used";
    $("lp-stat-verify").textContent = "Gate 1a · Gate 1b · Gate 2";
    $("lp-heal-tag").textContent = "1a · 1b · 2";
    $("lp-quick-actions").hidden = true;
    $("lp-action-detail").textContent = caption || "Click + Compile Datasheet to watch every stage execute live.";
  }
}

function setPipelineStage(activeStage, info) {
  const mapStage = activeStage === "queued" ? "intake" : activeStage === "repair" ? "verify" : activeStage;
  const activeIdx = PIPE_ORDER.indexOf(mapStage);
  if (activeIdx < 0) return;

  const chipLabel = (info && info.chip_id) || (state.chip && state.chip.chip_id) || "chip";
  const pill = $("pipe-chip-pill");
  if (activeStage === "done") {
    pill.textContent = chipLabel + " · verified";
    pill.className = "pill pass";
  } else if (activeStage === "failed") {
    pill.textContent = chipLabel + " · failed";
    pill.className = "pill fail";
  } else if (activeStage === "repair") {
    pill.textContent = chipLabel + " · self-heal";
    pill.className = "pill heal";
  } else {
    pill.textContent = chipLabel + " · " + activeStage;
    pill.className = "pill run";
  }

  for (let i = 0; i < PIPE_ORDER.length; i += 1) {
    const key = PIPE_ORDER[i];
    const step = $("pipe-track").querySelector('[data-step="' + key + '"]');
    if (!step) continue;
    step.classList.remove("active", "done", "heal", "fail");
    if (activeStage === "failed" && i === activeIdx) {
      step.classList.add("fail");
    } else if (activeStage === "done") {
      step.classList.add("done");
    } else if (i < activeIdx) {
      step.classList.add("done");
    } else if (i === activeIdx) {
      step.classList.add(activeStage === "repair" ? "heal" : "active");
    }
    if (i > 0) {
      const arrow = $("pipe-track").querySelector('[data-arrow="' + i + '"]');
      if (arrow) {
        arrow.classList.remove("active", "done");
        if (activeStage === "done" || i < activeIdx) arrow.classList.add("done");
        else if (i === activeIdx) arrow.classList.add("active");
      }
    }
  }

  const lpStages = ["intake", "triage", "extract", "codegen", "verify"];
  const lpIdx = activeStage === "done" ? 5 : Math.min(4, activeIdx);
  const lpPill = $("lp-status-pill");
  lpPill.textContent = pill.textContent;
  lpPill.className = pill.className;
  for (let i = 0; i < lpStages.length; i += 1) {
    const card = $("live-pipeline-view").querySelector('[data-lp="' + lpStages[i] + '"]');
    if (!card) continue;
    card.classList.remove("active", "done", "heal", "fail");
    if (activeStage === "failed" && i === lpIdx) card.classList.add("fail");
    else if (activeStage === "done" || i < lpIdx) card.classList.add("done");
    else if (i === lpIdx) card.classList.add(activeStage === "repair" ? "heal" : "active");
    if (i > 0) {
      const flow = $("live-pipeline-view").querySelector('[data-lp-arrow="' + i + '"]');
      if (flow) {
        flow.classList.remove("active", "done");
        if (activeStage === "done" || i < lpIdx) flow.classList.add("done");
        else if (i === lpIdx) flow.classList.add("active");
      }
    }
  }

  if (info) {
    if (info.pages_total) {
      const keptTxt = "Kept " + info.pages_kept + " / " + info.pages_total + " pages";
      $("pipe-meta-triage").textContent = keptTxt;
      $("lp-stat-triage").textContent = keptTxt + " (dropped " + (info.pages_total - info.pages_kept) + " irrelevant pages)";
    }
    if (info.cost_usd !== undefined && activeStage === "extract") {
      $("pipe-meta-extract").textContent = "Cost " + usd(info.cost_usd) + " · extracting";
      $("lp-stat-extract").textContent = "Running Muse Ember (low effort, cached prefix) · " + usd(info.cost_usd);
    }
    if (activeStage === "codegen") {
      $("pipe-meta-extract").textContent = "IR validated · " + usd(info.cost_usd);
      $("lp-stat-extract").textContent = "IR validated · " + usd(info.cost_usd);
      $("pipe-meta-codegen").textContent = "Rendered Rust ($0.00)";
      $("lp-stat-codegen").textContent = "Generated regs.rs, lib.rs, bus_sim.rs ($0.00)";
    }
    if (activeStage === "repair") {
      $("pipe-heal-tag").textContent = "xhigh heal #" + (info.retries || 1);
      $("lp-heal-tag").textContent = "xhigh heal #" + (info.retries || 1);
      $("pipe-meta-verify").textContent = "Cropping page -> RepairPatch";
      $("lp-stat-verify").textContent = "Gate failure detected -> cropping source PDF page at 200 DPI for xhigh repair";
    }
    if (activeStage === "done") {
      $("pipe-meta-codegen").textContent = "Rendered Rust ($0.00)";
      $("lp-stat-codegen").textContent = "Generated regs.rs, lib.rs, bus_sim.rs ($0.00)";
      $("pipe-meta-verify").textContent = "1a ✓ · 1b ✓ · 2 ✓" + (info.retries ? " (healed)" : "");
      $("lp-stat-verify").textContent = "Gate 1a ✓ · Gate 1b cargo test ✓ · Gate 2 bus_sim ✓" + (info.retries ? " (self-healed)" : "");
      $("pipe-meta-done").textContent = "Total " + usd(info.cost_usd) + " · ready";
      $("pipe-caption").textContent = chipLabel + " compiled and passed all 3 verification gates";
      $("lp-action-detail").textContent = chipLabel + " is verified and ready. Jump straight to the Robotics Simulation, inspect the generated Rust driver, or edit IR manually to fix any register.";
      $("lp-quick-actions").hidden = false;
    } else if (activeStage === "intake" || activeStage === "queued") {
      $("lp-stat-intake").textContent = chipLabel + " queued · pre-flight token guard passed";
      $("lp-action-detail").textContent = "Step 1: Checking PDF size, page count, and token budget before invoking Muse Ember.";
    } else if (activeStage === "triage") {
      $("pipe-caption").textContent = "Stage 1: filtering irrelevant mechanical & electrical pages for " + chipLabel;
      $("lp-stat-intake").textContent = "Pre-flight token check passed (<=195K)";
      $("lp-action-detail").textContent = "Step 2: Scanning pages at minimal effort to discard packaging/electrical clutter.";
    } else if (activeStage === "extract") {
      $("pipe-caption").textContent = "Stage 2: extracting structured register map for " + chipLabel + " using cached prompt prefix";
      $("lp-action-detail").textContent = "Step 3: Extracting registers and bitfields into strict JSON with prompt caching.";
    } else if (activeStage === "verify") {
      $("pipe-caption").textContent = "Stage 4: compiling Rust crate & running embedded-hal-mock bus simulation for " + chipLabel;
      $("lp-stat-verify").textContent = "Running Gate 1a invariants + cargo test + embedded-hal-mock...";
      $("lp-action-detail").textContent = "Step 5: Compiling #![no_std] Rust driver and simulating hardware bus transactions.";
    } else if (activeStage === "repair") {
      $("pipe-caption").textContent = "Stage 4 Self-Heal: cropping failing datasheet page at 200 DPI for xhigh repair";
      $("lp-action-detail").textContent = "Self-healing: A verification gate caught an issue — cropping that PDF page at 200 DPI for high-effort repair.";
    } else if (activeStage === "failed") {
      $("lp-action-detail").textContent = "A verification gate failed. Click Edit IR & Fix Manually below to inspect and repair the failing register.";
      $("lp-quick-actions").hidden = false;
    }
  }
}

function setSpend(spent, cap, cachePct, over200k, calls) {
  $("spend-usd").textContent = usd(spent);
  if (cap !== undefined) $("spend-cap").textContent = "/ " + usd(cap, 2);
  if (cachePct !== undefined && cachePct !== null) $("spend-cache").textContent = Number(cachePct).toFixed(1) + "%";
  if (over200k !== undefined) $("spend-200k").textContent = String(over200k);
  if (calls !== undefined && calls !== null) $("spend-calls").textContent = String(calls);
}

async function refreshBudget() {
  const b = await api("/api/budget");
  setSpend(b.total_cost_usd, b.hard_cap_usd, b.cache_hit_pct, b.calls_over_200k, b.total_calls);
  return b;
}

function gateBadge(label, value) {
  const cls = value === true ? "badge pass" : value === false ? "badge fail" : "badge";
  const mark = value === true ? "✓" : value === false ? "✗" : "·";
  return el("span", cls, label + " " + mark);
}

function matchesChipFilter(chip) {
  if (state.filter === "workspace") return chip.workspace === true;
  if (state.filter === "i2c") return chip.protocol === "i2c";
  if (state.filter === "spi") return chip.protocol === "spi";
  if (state.filter === "healed") return Boolean(chip.healed_on_attempt);
  return true;
}

function renderChips() {
  const query = $("chip-search").value.trim().toLowerCase();
  const list = $("chip-list");
  list.replaceChildren();
  const shown = state.chips.filter((c) => {
    if (!matchesChipFilter(c)) return false;
    if (!query) return true;
    return (c.chip_id + " " + c.part_number + " " + c.vendor + " " + c.protocol).toLowerCase().includes(query);
  });
  for (const chip of shown) {
    const li = el("li");
    if (state.chip && state.chip.chip_id === chip.chip_id) li.classList.add("active");
    li.append(el("span", "chip-name", chip.chip_id));
    if (chip.workspace) {
      li.append(el("span", "tier live", "Live"));
    } else {
      li.append(el("span", "tier", chip.tier ? "Tier " + chip.tier : "Custom"));
    }
    li.append(el("span", "chip-meta", chip.part_number + " · " + chip.vendor + " · " +
      chip.protocol.toUpperCase() + " · " + chip.registers + " regs"));
    const badges = el("span", "badges");
    badges.append(gateBadge("1a", chip.gate1a), gateBadge("1b", chip.gate1b), gateBadge("2", chip.gate2));
    if (chip.healed_on_attempt) badges.append(el("span", "badge heal", "healed #" + chip.healed_on_attempt));
    li.append(badges);
    li.addEventListener("click", () => selectChip(chip.chip_id));
    list.append(li);
  }
  const liveCount = state.chips.filter((c) => c.workspace).length;
  const suffix = liveCount ? " (" + liveCount + " compiled live)" : "";
  $("chip-count").textContent = shown.length + " of " + state.chips.length + " drivers" + suffix;
}

async function loadChips(preferChipId) {
  const data = await api("/api/chips");
  state.chips = data.chips;
  renderChips();
  const targetId = preferChipId || (state.chip ? state.chip.chip_id : null);
  const target = targetId ? state.chips.find((c) => c.chip_id === targetId) : null;
  if (target) {
    await selectChip(target.chip_id);
  } else if (state.chips.length) {
    const first = state.chips.find((c) => c.workspace) || state.chips.find((c) => c.demo) || state.chips[0];
    await selectChip(first.chip_id);
  }
}

function activeFileText() {
  if (Object.prototype.hasOwnProperty.call(state.files, state.file)) return state.files[state.file] || "";
  return state.extraFiles[state.file] || "";
}

function setEditMode(editing) {
  state.editingIr = editing;
  const isIr = state.file === "ir.json";
  $("btn-edit-ir").hidden = !isIr || editing;
  $("btn-rebuild-ir").hidden = !isIr || !editing;
  $("btn-cancel-ir").hidden = !isIr || !editing;
  $("code").hidden = editing || state.file === "robotics.sim" || state.file === "pipeline.live";
  $("ir-editor").hidden = !editing;
  if (editing) {
    $("ir-editor").value = state.files["ir.json"] || "";
    $("ir-editor").focus();
  }
}

function chipRoboticsProfile(chip, registers) {
  const names = registers.map((r) => r.name.toLowerCase()).join(" ");
  if (names.includes("pwm") || names.includes("led0") || (chip && chip.chip_id.includes("pca9685"))) {
    return { kind: "arm", label: "4-DOF Robotic Arm", sub: "PWM Joint Servo Controller", unit: "deg", metric: "Joint Angle" };
  }
  if (names.includes("accel") || names.includes("gyro") || names.includes("mag")) {
    return { kind: "drone", label: "Autonomous Quadrotor", sub: "6-Axis IMU Attitude Control", unit: "deg", metric: "Pitch / Roll" };
  }
  if (names.includes("current") || names.includes("shunt") || names.includes("voltage")) {
    return { kind: "power", label: "Mobile Robot Power Bus", sub: "Motor Current & Battery Guard", unit: "A", metric: "Bus Current" };
  }
  return { kind: "env", label: "Autonomous Field Rover", sub: "Environmental & Thermal Payload", unit: "C / %RH", metric: "Sensor Payload" };
}

function appendSimLog(text) {
  const log = $("sim-log");
  const row = el("div", "", text);
  log.prepend(row);
  while (log.children.length > 24) log.removeChild(log.lastChild);
}

function stepRoboticsSim(explicitReg) {
  if (!state.chip || !state.registers.length) return;
  const isSimTab = state.file === "robotics.sim";
  if (!isSimTab) return;
  if (!state.simRunning && !explicitReg) return;

  state.simTick += 1;
  state.simTxCount += 1;
  const load = Number($("sim-load").value || 35);
  const profile = chipRoboticsProfile(state.chip, state.registers);
  const bus = state.bus || { protocol: "i2c", address_bits: 8, byte_order: "big", i2c_addresses: ["0x00"], spi_read_mask: "0x80" };
  const devAddr = (bus.i2c_addresses && bus.i2c_addresses[0]) || "0x00";

  const reg = explicitReg || state.registers[state.simTick % state.registers.length];
  const width = reg.width_bits || 8;
  const wobble = Math.sin(state.simTick * 0.6) * (6 + load * 0.25);
  const sampleRaw = ((Math.round(Math.abs(wobble * 140)) + state.simTick * 17) & ((1 << Math.min(width, 16)) - 1));
  const addrInt = parseInt(reg.address, 16) || 0;
  const addrBytes = toBytes(addrInt, (bus.address_bits || 8) / 8, "big");
  const dataBytes = toBytes(sampleRaw, width / 8, bus.byte_order || "big");
  const fmt = (arr) => arr.map((b) => hexPad(b, 8)).join(", ");

  let wireText = "";
  let rustText = "";
  if (bus.protocol === "spi") {
    const mask = parseInt(bus.spi_read_mask || "0x80", 16) || 0x80;
    if (reg.access === "RO") {
      const rAddr = [addrBytes[0] | mask, ...addrBytes.slice(1)];
      wireText = "SPI tx(Write(&[" + fmt(rAddr) + "]), Read([" + fmt(dataBytes) + "]))";
      rustText = "driver.read_" + reg.snake + "()? -> " + hexPad(sampleRaw, width);
    } else {
      const wAddr = [addrBytes[0] & (~mask & 0xFF), ...addrBytes.slice(1)];
      wireText = "SPI tx(Write(&[" + fmt([...wAddr, ...dataBytes]) + "]))";
      rustText = "driver.write_" + reg.snake + "(" + hexPad(sampleRaw, width) + ")?";
    }
  } else if (reg.access === "RO") {
    wireText = "I2C write_read(" + devAddr + ", &[" + fmt(addrBytes) + "]) -> [" + fmt(dataBytes) + "]";
    rustText = "driver.read_" + reg.snake + "()? -> " + hexPad(sampleRaw, width);
  } else {
    wireText = "I2C write(" + devAddr + ", &[" + fmt([...addrBytes, ...dataBytes]) + "])";
    rustText = "driver.write_" + reg.snake + "(" + hexPad(sampleRaw, width) + ")?";
  }

  $("svg-robot-label").textContent = profile.label;
  $("svg-robot-sub").textContent = profile.sub;
  $("svg-driver-name").textContent = "Driver<" + bus.protocol.toUpperCase() + ">";
  $("svg-chip-box").textContent = state.chip.part_number;
  $("svg-bus-addr").textContent = bus.protocol === "i2c" ? "I2C ADDR " + devAddr : "SPI MASK " + (bus.spi_read_mask || "0x80");
  $("svg-reg-count").textContent = state.registers.length + " verified regs";
  $("svg-active-reg").textContent = reg.name.slice(0, 12) + " " + reg.address;
  $("svg-wire-frame").textContent = wireText;
  $("svg-rust-call").textContent = rustText;
  $("sim-tx-count").textContent = state.simTxCount + " frames";

  const tempVal = (21.5 + load * 0.22 + Math.sin(state.simTick * 0.5) * 0.8).toFixed(1);
  const humidVal = Math.min(98, Math.max(20, Math.round(32 + load * 0.58 + Math.cos(state.simTick * 0.4) * 3)));
  const angleVal = Math.round(wobble);
  if (profile.kind === "env") {
    const heaterOn = load >= 70;
    $("svg-telemetry-1").textContent = "Temp: " + tempVal + " C  |  Humidity: " + humidVal + " %RH";
    $("svg-telemetry-2").textContent = heaterOn ? "Heater ENABLED via CONFIG reg (condensation guard)" : "Heater OFF · Environmental envelope nominal";
    $("sim-impact").textContent = heaterOn ? "High humidity! Driver writes CONFIG bit to enable heater" : "Normal telemetry — driver polling registers at 10 Hz";
  } else if (profile.kind === "arm") {
    $("svg-telemetry-1").textContent = "Joint Servo Target: " + (90 + angleVal) + " deg  |  PWM: 50 Hz";
    $("svg-telemetry-2").textContent = load > 75 ? "Torque limit clamp active" : "Trajectory tracking nominal";
    $("sim-impact").textContent = "Driver streams PWM duty cycles without runtime allocations";
  } else if (profile.kind === "power") {
    const amps = (0.8 + load * 0.045).toFixed(2);
    $("svg-telemetry-1").textContent = "Bus Current: " + amps + " A  |  Pack: 11.8 V";
    $("svg-telemetry-2").textContent = load > 80 ? "Over-current warning threshold reached" : "Power rail within nominal limits";
    $("sim-impact").textContent = "Real-time shunt ADC reads protect motor ESCs";
  } else {
    $("svg-telemetry-1").textContent = "Pitch: " + angleVal + " deg  |  Roll: " + (-Math.round(angleVal * 0.6)) + " deg";
    $("svg-telemetry-2").textContent = load > 75 ? "High-G turbulence compensation active" : "PID hover loop stabilized";
    $("sim-impact").textContent = "Deterministic #![no_std] reads keep flight loop jitter-free";
  }

  const rig = $("svg-drone-rig");
  const tilt = (wobble * 0.45).toFixed(1);
  const dy = (Math.sin(state.simTick * 0.6) * 4).toFixed(1);
  rig.setAttribute("transform", "translate(117," + (134 + Number(dy)) + ") rotate(" + tilt + ")");

  const rotorSpan = state.simTick % 2 === 0 ? 24 : 10;
  $("svg-rotor-left").setAttribute("x1", String(-58 - rotorSpan));
  $("svg-rotor-left").setAttribute("x2", String(-58 + rotorSpan));
  $("svg-rotor-right").setAttribute("x1", String(58 - rotorSpan));
  $("svg-rotor-right").setAttribute("x2", String(58 + rotorSpan));

  const armAngle = ((load - 35) * 0.45 + Math.sin(state.simTick * 0.5) * 14) * Math.PI / 180;
  const tx = Math.round(Math.sin(armAngle) * 34);
  const ty = Math.round(Math.cos(armAngle) * 34);
  $("svg-arm-seg1").setAttribute("x2", String(tx));
  $("svg-arm-seg1").setAttribute("y2", String(ty));
  $("svg-arm-tip").setAttribute("cx", String(tx));
  $("svg-arm-tip").setAttribute("cy", String(ty));

  const packetY = 122 + (state.simTick % 3) * 6;
  $("svg-packet-dot").setAttribute("cy", String(packetY));
  $("svg-loop-status").textContent = load > 80 ? "ACTUATOR GUARD ACTIVE · 10 Hz" : "LOOP OK · 10 Hz · 0 FAULTS";

  const yNorm = Math.round(138 - Math.min(44, Math.max(4, 16 + load * 0.22 + Math.sin(state.simTick * 0.6) * 10)));
  state.simWave.push(yNorm);
  if (state.simWave.length > 15) state.simWave.shift();
  const pts = state.simWave.map((yv, idx) => (432 + idx * 21) + "," + yv).join(" ");
  if (pts) $("svg-wave").setAttribute("points", pts);

  appendSimLog("#" + String(state.simTxCount).padStart(3, "0") + "  " + rustText + "   [" + wireText + "]");
}

function syncRoboticsTimer() {
  if (state.simTimer !== null) {
    clearInterval(state.simTimer);
    state.simTimer = null;
  }
  if (state.file === "robotics.sim" && state.simRunning) {
    stepRoboticsSim();
    state.simTimer = setInterval(() => stepRoboticsSim(), 650);
  }
}

async function selectChip(chipId) {
  const chip = state.chips.find((c) => c.chip_id === chipId);
  if (!chip) return;
  state.chip = chip;
  state.selectedReg = null;
  state.fieldValues.clear();
  state.simWave = [];
  state.simTxCount = 0;
  $("reg-inspector").hidden = true;
  setEditMode(false);
  renderChips();
  const data = await api("/api/chips/" + encodeURIComponent(chipId) + "/files");
  state.files = data.files;
  state.extraFiles = data.extra_files || {};
  state.bus = data.bus || null;
  state.registers = data.registers;
  state.sourcePages = data.source_pages;
  state.regByName = new Map(data.registers.map((r) => [r.name, r]));
  state.pageCount = chip.page_count || 0;
  $("pdf-chip").textContent = chip.part_number + " (" + chip.vendor + ")";
  $("pg-total").textContent = "/ " + (state.pageCount || "–");
  $("btn-cargo-one").replaceChildren("Cargo Test (" + chip.chip_id + ") ", el("span", "price", "$0.00"));
  $("btn-recompile").textContent = "Recompile " + chip.chip_id;
  $("btn-recompile").disabled = state.busy || !chip.pdf_available;
  $("btn-download").disabled = false;
  $("reg-search").value = "";
  renderRegisterList();
  renderCode();
  showPage(state.sourcePages.length ? state.sourcePages[0] : 1);
  if (chip.workspace) {
    setPipelineStage("done", { chip_id: chip.chip_id, cost_usd: 0, retries: chip.healed_on_attempt || 0 });
  }
}

function renderRegisterList() {
  const query = $("reg-search").value.trim().toLowerCase();
  const box = $("reglist");
  box.replaceChildren();
  const shown = state.registers.filter((r) =>
    !query || (r.name + " " + r.address + " " + (r.description || "")).toLowerCase().includes(query)
  );
  $("reg-count").textContent = shown.length + " / " + state.registers.length + " regs";
  for (const reg of shown) {
    const cls = state.selectedReg && state.selectedReg.name === reg.name ? "current" : "";
    const b = el("button", cls, reg.name + " " + reg.address + " p." + reg.source_page);
    b.type = "button";
    b.title = reg.access + ", " + reg.fields + " field(s)";
    b.addEventListener("click", () => jumpToRegister(reg.name));
    box.append(b);
  }
}

function renderJumps() {
  const box = $("pg-jumps");
  box.replaceChildren();
  for (const page of state.sourcePages) {
    const b = el("button", page === state.page ? "current" : "", "p." + page);
    b.type = "button";
    b.addEventListener("click", () => showPage(page));
    box.append(b);
  }
}

function applyZoom() {
  const img = $("pdf-img");
  img.classList.remove("zoom-125", "zoom-160");
  if (state.zoom === "125") img.classList.add("zoom-125");
  if (state.zoom === "160") img.classList.add("zoom-160");
  for (const btn of $("pdf-zoom").querySelectorAll("button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.zoom === state.zoom));
  }
}

function showPage(page) {
  const chip = state.chip;
  if (!chip) return;
  const max = state.pageCount || page;
  state.page = Math.min(Math.max(1, Number(page) || 1), max);
  $("pg-num").value = String(state.page);
  renderJumps();
  const img = $("pdf-img");
  const empty = $("pdf-empty");
  if (!chip.pdf_available) {
    img.hidden = true;
    empty.hidden = false;
    empty.replaceChildren(
      el("p", "", "The datasheet PDF for " + chip.chip_id + " is not present locally."),
      el("p", "", "Upload the PDF using + Compile Datasheet or fetch it with:"),
      el("code", "", "python scripts/fetch_datasheets.py --chips " + chip.chip_id),
    );
    return;
  }
  empty.hidden = true;
  img.hidden = false;
  img.alt = chip.chip_id + " datasheet page " + state.page;
  img.src = "/api/chips/" + encodeURIComponent(chip.chip_id) + "/page/" + state.page;
  applyZoom();
}

function lineTarget(text) {
  const trimmed = text.trim();
  if (trimmed.startsWith("// @reg ")) {
    const reg = state.regByName.get(trimmed.slice(8).split(" ")[0]);
    return reg ? { page: reg.source_page, name: reg.name } : null;
  }
  if (trimmed.startsWith("\"source_page\":")) {
    const page = parseInt(trimmed.slice(14).replace(",", "").trim(), 10);
    return Number.isFinite(page) ? { page } : null;
  }
  if (trimmed.startsWith("\"name\":")) {
    const name = trimmed.slice(7).replace(",", "").trim().split("\"").join("");
    const reg = state.regByName.get(name);
    return reg ? { page: reg.source_page, name: reg.name } : null;
  }
  return null;
}

function renderCode() {
  for (const tab of $("tabs").querySelectorAll("button")) {
    tab.setAttribute("aria-selected", String(tab.dataset.file === state.file));
  }
  const isSim = state.file === "robotics.sim";
  const isLivePipe = state.file === "pipeline.live";
  const isCustomPane = isSim || isLivePipe;
  $("robotics-view").hidden = !isSim;
  $("live-pipeline-view").hidden = !isLivePipe;
  $("reg-bar").hidden = isCustomPane;
  $("reglist").hidden = isCustomPane;
  $("btn-copy-code").hidden = isCustomPane;
  if (isCustomPane) {
    $("reg-inspector").hidden = true;
    setEditMode(false);
    $("code").hidden = true;
    if (isSim) {
      $("code-meta").textContent = state.chip ? state.chip.chip_id + " · hardware-in-the-loop sim" : "";
      $("sim-log").replaceChildren();
    } else {
      $("code-meta").textContent = "live 5-stage compiler board";
    }
    syncRoboticsTimer();
    return;
  }
  syncRoboticsTimer();
  setEditMode(false);
  const text = activeFileText();
  const lines = text.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  const frag = document.createDocumentFragment();
  lines.forEach((line, i) => {
    const row = el("div", "ln");
    row.append(el("span", "no", i + 1), el("span", "", line));
    const target = lineTarget(line);
    if (target) {
      row.classList.add("jump");
      row.title = "Jump to datasheet page " + target.page;
      if (target.name) row.dataset.reg = target.name;
      row.addEventListener("click", () => showPage(target.page));
    }
    frag.append(row);
  });
  const code = $("code");
  code.replaceChildren(frag);
  code.scrollTop = 0;
  $("code-meta").textContent = state.chip ? state.chip.chip_id + "/" + state.file + " · " + lines.length + " lines" : "";
}

function resetRegisterValue(reg) {
  const raw = reg.reset_value ? parseInt(reg.reset_value, 16) : 0;
  state.fieldValues.clear();
  for (const bf of reg.bitfields || []) {
    const val = (raw >>> bf.lsb) & bf.mask_int;
    state.fieldValues.set(bf.name, val);
  }
  state.fieldValues.set("__raw__", raw);
}

function computePackedRegister(reg) {
  const width = reg.width_bits || 8;
  const widthMask = width >= 32 ? 0xFFFFFFFF : ((1 << width) - 1);
  if (!(reg.bitfields || []).length) {
    return (Number(state.fieldValues.get("__raw__")) || 0) & widthMask;
  }
  let packed = (reg.reset_value ? parseInt(reg.reset_value, 16) : 0) & widthMask;
  for (const bf of reg.bitfields) {
    const mask = (bf.mask_int << bf.lsb) >>> 0;
    const val = (Number(state.fieldValues.get(bf.name)) || 0) & bf.mask_int;
    packed = ((packed & (~mask >>> 0)) | ((val << bf.lsb) >>> 0)) >>> 0;
  }
  return packed & widthMask;
}

function toBytes(value, nbytes, byteOrder) {
  const out = [];
  for (let i = 0; i < nbytes; i += 1) {
    const shift = byteOrder === "little" ? i * 8 : (nbytes - 1 - i) * 8;
    out.push((value >>> shift) & 0xFF);
  }
  return out;
}

function updateInspectorOutput() {
  const reg = state.selectedReg;
  if (!reg) return;
  const width = reg.width_bits || 8;
  const packed = computePackedRegister(reg);
  const hexVal = hexPad(packed, width);
  $("insp-val").textContent = hexVal + "  (" + binPad(packed, width) + ")";

  const bus = state.bus || { protocol: "i2c", address_bits: 8, byte_order: "big", i2c_addresses: ["0x00"], spi_read_mask: "0x80" };
  const addrInt = parseInt(reg.address, 16) || 0;
  const addrBytes = toBytes(addrInt, (bus.address_bits || 8) / 8, "big");
  const dataBytes = toBytes(packed, width / 8, bus.byte_order || "big");
  const fmt = (arr) => arr.map((b) => hexPad(b, 8)).join(", ");
  if (bus.protocol === "spi") {
    const mask = parseInt(bus.spi_read_mask || "0x80", 16) || 0x80;
    if (reg.access === "RO") {
      const rAddr = [addrBytes[0] | mask, ...addrBytes.slice(1)];
      $("insp-wire").textContent = "SPI read: Write(&[" + fmt(rAddr) + "]), Read(" + dataBytes.length + "B)";
    } else {
      const wAddr = [addrBytes[0] & (~mask & 0xFF), ...addrBytes.slice(1)];
      $("insp-wire").textContent = "SPI write: Write(&[" + fmt([...wAddr, ...dataBytes]) + "])";
    }
  } else {
    const dev = (bus.i2c_addresses && bus.i2c_addresses[0]) || "0x00";
    if (reg.access === "RO") {
      $("insp-wire").textContent = "I2C write_read(" + dev + ", &[" + fmt(addrBytes) + "], &mut buf[" + dataBytes.length + "])";
    } else {
      $("insp-wire").textContent = "I2C write(" + dev + ", &[" + fmt([...addrBytes, ...dataBytes]) + "])";
    }
  }

  if (reg.access === "RO") {
    $("insp-rust").textContent = "let val = driver.read_" + reg.snake + "()?;";
  } else if (reg.bits_struct && (reg.bitfields || []).some((bf) => bf.setter)) {
    const baseHex = reg.reset_value || hexPad(0, width);
    const chain = reg.bitfields
      .filter((bf) => bf.setter)
      .map((bf) => ".with_" + bf.method + "(" + (state.fieldValues.get(bf.name) || 0) + ")")
      .join("");
    $("insp-rust").textContent = "let r = regs::" + reg.bits_struct + "::from_raw(" + baseHex + ")" + chain + "; driver.write_" + reg.snake + "(r.raw())?;";
  } else {
    $("insp-rust").textContent = "driver.write_" + reg.snake + "(" + hexVal + ")?;";
  }
}

function renderInspector(reg) {
  state.selectedReg = reg;
  resetRegisterValue(reg);
  $("insp-name").textContent = reg.name;
  $("insp-addr").textContent = reg.address + " · " + reg.width_bits + "-bit";
  $("insp-access").textContent = reg.access;
  $("insp-reset").textContent = "reset " + (reg.reset_value || "n/a");
  $("insp-page").textContent = "datasheet p." + reg.source_page;
  $("insp-desc").textContent = reg.description || "";
  const grid = $("insp-fields");
  grid.replaceChildren();
  const bfs = reg.bitfields || [];
  if (bfs.length) {
    for (const bf of bfs) {
      const card = el("div", "bf-card");
      const top = el("div", "bf-top");
      top.append(el("strong", "", bf.name), el("span", "muted", "[" + bf.msb + ":" + bf.lsb + "] " + bf.access));
      const row = el("div", "bf-input-row");
      const inp = document.createElement("input");
      inp.type = "number";
      inp.min = "0";
      inp.max = String(bf.mask_int);
      inp.value = String(state.fieldValues.get(bf.name) || 0);
      inp.disabled = !bf.setter;
      inp.addEventListener("input", () => {
        const clamped = Math.max(0, Math.min(bf.mask_int, parseInt(inp.value, 10) || 0));
        state.fieldValues.set(bf.name, clamped);
        updateInspectorOutput();
      });
      row.append(inp, el("span", "muted", "0.." + bf.mask_int));
      card.append(top, row);
      if (bf.description) card.append(el("div", "bf-desc", bf.description));
      grid.append(card);
    }
  } else {
    const card = el("div", "bf-card");
    const top = el("div", "bf-top");
    top.append(el("strong", "", "raw value"), el("span", "muted", "[" + (reg.width_bits - 1) + ":0] " + reg.access));
    const row = el("div", "bf-input-row");
    const inp = document.createElement("input");
    inp.type = "text";
    inp.value = reg.reset_value || "0x00";
    inp.disabled = reg.access === "RO";
    inp.addEventListener("input", () => {
      const parsed = parseInt(inp.value.trim(), 16);
      state.fieldValues.set("__raw__", Number.isFinite(parsed) ? parsed : 0);
      updateInspectorOutput();
    });
    row.append(inp, el("span", "muted", "hex"));
    card.append(top, row);
    grid.append(card);
  }
  $("reg-inspector").hidden = false;
  updateInspectorOutput();
  renderRegisterList();
}

function jumpToRegister(name) {
  const reg = state.regByName.get(name);
  if (!reg) return;
  showPage(reg.source_page);
  renderInspector(reg);
  if (state.editingIr || state.file === "robotics.sim" || state.file === "pipeline.live") return;
  const row = $("code").querySelector("[data-reg=\"" + CSS.escape(name) + "\"]");
  if (!row) return;
  for (const old of $("code").querySelectorAll(".flash")) old.classList.remove("flash");
  row.classList.add("flash");
  row.scrollIntoView({ block: "center" });
}

function openDrawer() {
  $("drawer").classList.remove("collapsed");
}

function logLine(text, cls) {
  const log = $("log");
  const line = el("div", "line" + (cls ? " " + cls : ""), text);
  log.append(line);
  const body = $("drawer-body");
  body.scrollTop = body.scrollHeight;
}

function classify(line) {
  if (line.startsWith("$ ")) return "meta";
  if (line.includes("test result: ok") || line.includes("gate2=pass")) return "pass";
  if (line.includes("FAILED") || line.includes("panicked") || line.startsWith("error") || line.includes("gate1a=fail")) return "fail";
  if (line.startsWith("warning")) return "heal";
  return "";
}

function setStatus(text, cls) {
  const pill = $("drawer-status");
  pill.textContent = text;
  pill.className = "pill" + (cls ? " " + cls : "");
}

function setBusy(busy) {
  state.busy = busy;
  const ids = ["btn-new-driver", "btn-recompile", "btn-cargo-one", "btn-cargo-all", "btn-demo", "btn-demo-heal", "btn-rebuild-ir"];
  for (const id of ids) {
    const node = $(id);
    if (node) node.disabled = busy;
  }
  if (!busy && state.chip) {
    $("btn-recompile").disabled = !state.chip.pdf_available;
  }
}

function mark(value) {
  return value === true ? "✓" : value === false ? "✗" : "·";
}

function stageRow(ev) {
  let row = state.stageRows.get(ev.chip_id);
  if (!row) {
    row = el("tr");
    for (let i = 0; i < 9; i += 1) row.append(el("td"));
    state.stageRows.set(ev.chip_id, row);
    $("stages-body").append(row);
  }
  const pages = ev.pages_total ? ev.pages_kept + "/" + ev.pages_total : "–";
  const values = [ev.chip_id, ev.stage, ev.effort || "–", pages, mark(ev.gate1a), mark(ev.gate1b),
    mark(ev.gate2), ev.retries, usd(ev.cost_usd)];
  values.forEach((v, i) => { row.children[i].textContent = String(v); });
  const stageCell = row.children[1];
  stageCell.className = ev.stage === "done" ? "pass" : ev.stage === "failed" ? "fail" : ev.stage === "repair" ? "heal" : "";
  [4, 5, 6].forEach((i, k) => {
    const g = [ev.gate1a, ev.gate1b, ev.gate2][k];
    row.children[i].className = g === true ? "pass" : g === false ? "fail" : "";
  });
}

let completedChipId = null;

function handleEvent(ev, kind, source) {
  if (ev.type === "log") {
    logLine(ev.line, classify(ev.line));
  } else if (ev.type === "cargo_summary") {
    const ok = ev.failed === 0 && ev.exit_code === 0;
    $("drawer-summary").textContent = ev.passed + " passed · " + ev.failed + " failed · cargo exit " + ev.exit_code;
    logLine("cargo test: " + ev.passed + " passed, " + ev.failed + " failed, exit " + ev.exit_code, ok ? "pass" : "fail");
    setStatus(ok ? "pass" : "fail", ok ? "pass" : "fail");
  } else if (ev.type === "stage") {
    stageRow(ev);
    setPipelineStage(ev.stage, ev);
    const effort = ev.effort ? " (" + ev.effort + ")" : "";
    const cls = ev.stage === "done" ? "pass" : ev.stage === "failed" ? "fail" : ev.stage === "repair" ? "heal" : "";
    logLine("[" + ev.chip_id + "] " + ev.stage + effort + "  chip " + usd(ev.cost_usd) + "  total " + usd(ev.spend_usd), cls);
    if (ev.spend_usd !== null && ev.spend_usd !== undefined) setSpend(ev.spend_usd, undefined, ev.cache_hit_pct, undefined, ev.calls);
  } else if (ev.type === "compile_summary") {
    const ok = ev.failed === 0;
    if (ev.chip_id) completedChipId = ev.chip_id;
    $("drawer-summary").textContent = ev.passed + " passed (" + ev.healed + " healed) · " + ev.failed + " failed · total " + usd(ev.spend_usd);
    setStatus(ok ? "pass" : "fail", ok ? "pass" : "fail");
    if (ok) setPipelineStage("done", { chip_id: ev.chip_id || "demo", cost_usd: ev.spend_usd, retries: ev.healed });
  } else if (ev.type === "rebuild_summary") {
    completedChipId = ev.chip_id;
    const ok = ev.all_passed === true;
    $("drawer-summary").textContent = ev.chip_id + " rebuild · 1a " + mark(ev.gate1a) + " 1b " + mark(ev.gate1b) + " 2 " + mark(ev.gate2);
    setStatus(ok ? "pass" : "fail", ok ? "pass" : "fail");
    setPipelineStage(ok ? "done" : "failed", { chip_id: ev.chip_id, cost_usd: 0, retries: 0 });
  } else if (ev.type === "error") {
    logLine(ev.message, "fail");
    setStatus("error", "fail");
  } else if (ev.type === "end") {
    source.close();
    logLine("finished in " + ev.elapsed_s + " s", "meta");
    setBusy(false);
    refreshBudget().catch(() => {});
    if (kind === "compile" || kind === "rebuild") {
      const target = completedChipId;
      completedChipId = null;
      loadChips(target).catch(() => {});
    }
  }
}

function streamJob(jobId, kind) {
  const source = new EventSource("/api/jobs/" + encodeURIComponent(jobId) + "/events");
  source.onmessage = (msg) => handleEvent(JSON.parse(msg.data), kind, source);
  source.onerror = () => {
    if (source.readyState === EventSource.CLOSED) setBusy(false);
  };
}

function startOutput(kind, title) {
  openDrawer();
  $("log").replaceChildren();
  $("drawer-summary").textContent = title;
  $("stages").hidden = kind !== "compile";
  $("stages-body").replaceChildren();
  state.stageRows.clear();
  completedChipId = null;
  setStatus("running", "run");
  if (kind === "compile") {
    resetPipelineBoard("Starting live pipeline...", "running", "run");
    setPipelineStage("intake", { chip_id: "intake" });
    state.file = "pipeline.live";
    renderCode();
  } else if (kind === "rebuild") {
    resetPipelineBoard("Rebuilding crate locally ($0.00)...", "rebuild", "run");
    setPipelineStage("codegen", { chip_id: state.chip ? state.chip.chip_id : "chip", cost_usd: 0 });
    state.file = "pipeline.live";
    renderCode();
  }
}

async function runCargo(scope) {
  if (state.busy) return;
  if (scope === "chip" && !state.chip) return;
  if ($("proof").open) $("proof").close();
  const title = scope === "all" ? "cargo test --workspace (36 crates)" : "cargo test -p " + state.chip.chip_id;
  setBusy(true);
  startOutput("cargo", title);
  try {
    const job = await api("/api/jobs/cargo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope, chip_id: state.chip ? state.chip.chip_id : null }),
    });
    streamJob(job.job_id, "cargo");
  } catch (err) {
    logLine(String(err.message || err), "fail");
    setStatus("error", "fail");
    setBusy(false);
  }
}

async function rebuildEditedIr() {
  if (state.busy || !state.chip) return;
  const chipId = state.chip.chip_id;
  const raw = $("ir-editor").value;
  setBusy(true);
  startOutput("rebuild", "rebuild " + chipId + " from edited ir.json ($0.00)");
  try {
    const job = await api("/api/chips/" + encodeURIComponent(chipId) + "/rebuild", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ir: raw }),
    });
    setEditMode(false);
    streamJob(job.job_id, "rebuild");
  } catch (err) {
    logLine(String(err.message || err), "fail");
    setStatus("error", "fail");
    setBusy(false);
  }
}

function setIntakeTab(source) {
  for (const tab of $("intake-tabs").querySelectorAll("button")) {
    tab.setAttribute("aria-selected", String(tab.dataset.source === source));
  }
  $("src-upload").hidden = source !== "upload";
  $("src-url").hidden = source !== "url";
  $("src-corpus").hidden = source !== "corpus";
}

function showIntakeError(message) {
  const node = $("intake-error");
  node.hidden = !message;
  node.textContent = message || "";
}

function populateStaged(data) {
  state.staged = data;
  showIntakeError("");
  $("staged-filename").textContent = data.filename;
  $("staged-stats").textContent = data.page_count + " pages · " + Math.max(1, Math.round(data.file_size_bytes / 1024)) + " KB";
  $("staged-img").src = "/api/datasheets/staged/" + encodeURIComponent(data.stage_id) + "/page/1";
  $("f-part").value = data.suggested.part_number || "";
  $("f-chip-id").value = data.suggested.chip_id || "";
  $("f-vendor").value = data.suggested.vendor || "";
  $("f-protocol").value = data.suggested.protocol === "spi" ? "spi" : "i2c";
  $("f-inject-fault").checked = false;
  $("staged-model").textContent = data.quote.model;
  $("staged-est").textContent = "~" + usd(data.estimated_cost_usd) + " (" + data.page_count + " pages)";
  $("staged-budget").textContent = usd(data.quote.budget.total_cost_usd) + " spent · " + usd(data.quote.budget.remaining_usd) + " left of " + usd(data.quote.budget.hard_cap_usd, 2);
  $("staged-sha").textContent = data.sha256.slice(0, 16) + "…";
  if (!data.quote.has_api_key) {
    showIntakeError("MODEL_API_KEY (or MUSE_API_KEY) is not set in <repo>/.env, so a live compile cannot run.");
  }
  $("intake-compile").disabled = !data.quote.has_api_key;
  $("staged-panel").hidden = false;
  resetPipelineBoard("PDF validated (" + data.page_count + " pages) — ready to compile " + data.suggested.part_number, "staged", "run");
  setPipelineStage("intake", { chip_id: data.suggested.chip_id });
  $("pipe-meta-intake").textContent = data.page_count + "p validated · est " + usd(data.estimated_cost_usd);
}

async function ensureCatalogLoaded() {
  if (state.catalogLoaded) return;
  const data = await api("/api/datasheets/catalog");
  const sel = $("corpus-select");
  sel.replaceChildren();
  for (const ds of data.datasheets) {
    const opt = el("option", "", ds.part_number + " (" + ds.chip_id + ") · " + ds.vendor + " · " + ds.protocol.toUpperCase() + " · " + (ds.page_count || "?") + "p");
    opt.value = ds.chip_id;
    sel.append(opt);
  }
  state.catalogLoaded = true;
}

async function openIntake(initialChipId) {
  if (state.busy) return;
  state.staged = null;
  $("staged-panel").hidden = true;
  showIntakeError("");
  $("dropzone-label").textContent = "Drop a PDF datasheet here or click to browse";
  $("pdf-file").value = "";
  await ensureCatalogLoaded().catch(() => {});
  if (initialChipId) {
    setIntakeTab("corpus");
    $("corpus-select").value = initialChipId;
    $("intake").showModal();
    await stageFromCorpus(initialChipId);
  } else {
    setIntakeTab("upload");
    $("intake").showModal();
  }
}

async function uploadPdfFile(file) {
  if (!file) return;
  showIntakeError("");
  $("dropzone-label").textContent = "Inspecting " + file.name + "…";
  try {
    const data = await api("/api/datasheets/upload?filename=" + encodeURIComponent(file.name), {
      method: "POST",
      headers: { "Content-Type": "application/pdf" },
      body: file,
    });
    $("dropzone-label").textContent = "Loaded " + file.name;
    populateStaged(data);
  } catch (err) {
    $("dropzone-label").textContent = "Drop a PDF datasheet here or click to browse";
    showIntakeError(String(err.message || err));
  }
}

async function stageFromUrl() {
  const url = $("pdf-url-input").value.trim();
  if (!url) return;
  showIntakeError("");
  $("btn-fetch-url").disabled = true;
  try {
    const data = await api("/api/datasheets/from-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    populateStaged(data);
  } catch (err) {
    showIntakeError(String(err.message || err));
  } finally {
    $("btn-fetch-url").disabled = false;
  }
}

async function stageFromCorpus(chipId) {
  const chosen = chipId || $("corpus-select").value;
  if (!chosen) return;
  showIntakeError("");
  $("btn-stage-corpus").disabled = true;
  try {
    const data = await api("/api/datasheets/from-corpus", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chip_id: chosen }),
    });
    populateStaged(data);
  } catch (err) {
    showIntakeError(String(err.message || err));
  } finally {
    $("btn-stage-corpus").disabled = false;
  }
}

async function submitStagedCompile() {
  if (!state.staged || state.busy) return;
  const partNumber = $("f-part").value.trim();
  const chipId = $("f-chip-id").value.trim();
  const vendor = $("f-vendor").value.trim();
  const protocol = $("f-protocol").value;
  const injectFault = $("f-inject-fault").checked;
  if (!partNumber || !chipId || !vendor) {
    showIntakeError("Part Number, Crate / Chip ID, and Vendor are required.");
    return;
  }
  const payload = {
    confirm: true,
    nonce: state.staged.quote.nonce,
    stage_id: state.staged.stage_id,
    chip_id: chipId,
    part_number: partNumber,
    vendor,
    protocol,
    inject_fault: injectFault,
  };
  $("intake").close();
  setBusy(true);
  startOutput("compile", "compile " + partNumber + " (" + chipId + ")" + (injectFault ? " + fault self-heal" : ""));
  try {
    const job = await api("/api/compile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    streamJob(job.job_id, "compile");
  } catch (err) {
    logLine(String(err.message || err), "fail");
    setStatus("error", "fail");
    setBusy(false);
  }
}

let pendingCompile = null;

async function openConfirm(injectFault) {
  if (state.busy) return;
  if ($("proof").open) $("proof").close();
  const quote = await api("/api/compile/quote");
  pendingCompile = { nonce: quote.nonce, injectFault };
  $("confirm-what").textContent = injectFault
    ? "Compiles the 3 benchmark demo chips live and plants a labelled fault in the first one, so the xhigh repair loop has to heal it."
    : "Compiles the 3 benchmark demo chips live: minimal triage, cached low extract, codegen, Gates 1a/1b/2, xhigh repair on failure.";
  $("confirm-model").textContent = quote.model;
  $("confirm-chips").textContent = quote.demo_chips.join(", ");
  $("confirm-spent").textContent = usd(quote.budget.total_cost_usd);
  $("confirm-remaining").textContent = usd(quote.budget.remaining_usd) + " of " + usd(quote.budget.hard_cap_usd, 2);
  const error = $("confirm-error");
  error.hidden = quote.has_api_key;
  error.textContent = quote.has_api_key ? "" : "MODEL_API_KEY (or MUSE_API_KEY) is not set in <repo>/.env, so a live compile cannot run.";
  $("confirm-go").disabled = !quote.has_api_key;
  $("confirm").showModal();
}

async function confirmCompile() {
  const pending = pendingCompile;
  pendingCompile = null;
  $("confirm").close();
  if (!pending || state.busy) return;
  setBusy(true);
  startOutput("compile", pending.injectFault ? "live demo + fault self-heal" : "live demo compile");
  try {
    const job = await api("/api/compile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true, nonce: pending.nonce, inject_fault: pending.injectFault }),
    });
    streamJob(job.job_id, "compile");
  } catch (err) {
    logLine(String(err.message || err), "fail");
    setStatus("error", "fail");
    setBusy(false);
  }
}

function fillTable(table, headers, rows, numeric) {
  table.replaceChildren();
  const head = el("thead");
  const hr = el("tr");
  headers.forEach((h, i) => hr.append(el("th", numeric.includes(i) ? "num" : "", h)));
  head.append(hr);
  const body = el("tbody");
  for (const r of rows) {
    const tr = el("tr");
    r.forEach((v, i) => tr.append(el("td", numeric.includes(i) ? "num" : "", v)));
    body.append(tr);
  }
  table.append(head, body);
}

function ratio(v) {
  return Number(v).toFixed(3);
}

async function openProof() {
  const data = await api("/api/benchmark");
  const report = data.report;
  if (report) {
    const cs = report.corpus_summary;
    const g = report.gate3_ground_truth;
    const a = report.ablation;
    const sp = report.spend_summary;
    if (cs) $("kpi-chips").textContent = cs.gate2_pass_count + " / " + cs.total_chips + " (" + cs.total_pdf_pages.toLocaleString() + "p)";
    if (g) $("kpi-f1").textContent = ratio(g.macro_avg.register_f1) + " (" + g.per_chip.length + " chips)";
    if (a) $("kpi-save").textContent = a.cost_reduction_x.toFixed(2) + "x cheaper";
    if (sp) $("kpi-200k").textContent = String(sp.calls_over_200k);

    const rows = g.per_chip.map((c) => [c.chip_id, c.gt_registers, c.pred_registers, ratio(c.register_precision),
      ratio(c.register_recall), ratio(c.register_f1), ratio(c.reset_value_accuracy), ratio(c.access_mode_accuracy),
      ratio(c.bitfield_span_f1)]);
    const m = g.macro_avg;
    rows.push(["macro (" + g.per_chip.length + " chips)", "", "", ratio(m.register_precision), ratio(m.register_recall),
      ratio(m.register_f1), ratio(m.reset_value_accuracy), ratio(m.access_mode_accuracy), ratio(m.bitfield_span_f1)]);
    fillTable($("proof-gate3"), ["Chip", "GT regs", "Pred regs", "Precision", "Recall", "F1", "Reset", "Access",
      "Bitfield F1"], rows, [1, 2, 3, 4, 5, 6, 7, 8]);
    fillTable($("proof-ablation"), ["Metric", "All-xhigh, no triage", "Cascade"], [
      ["Cost (USD)", usd(a.baseline_cost_usd), usd(a.cascade_cost_usd)],
      ["Register F1", ratio(a.baseline_register_f1), ratio(a.cascade_register_f1)],
      ["Bitfield F1", ratio(a.baseline_bitfield_f1), ratio(a.cascade_bitfield_f1)],
      ["Wall clock (s)", a.baseline_wall_s.toFixed(1), a.cascade_wall_s.toFixed(1)],
      ["Cost reduction", "", a.cost_reduction_x.toFixed(2) + "x"],
      ["Chips", a.chips.join(", "), ""],
    ], [1, 2]);
  }
  fillTable($("proof-trace"), ["UTC", "Chip", "Stage", "Effort", "In", "Cached", "Out", "Cost", "ms", "Status"],
    data.recent_trace.slice().reverse().map((r) => [r.timestamp_utc.replace("T", " ").slice(0, 19), r.chip_id, r.stage,
      r.reasoning_effort, r.input_tokens.toLocaleString(), r.cached_tokens.toLocaleString(),
      r.output_tokens.toLocaleString(), usd(r.cost_usd, 5), r.latency_ms.toLocaleString(), r.status]),
    [4, 5, 6, 7, 8]);
  $("proof").showModal();
  $("proof-scroll").scrollTop = 0;
}

function copyText(text, button) {
  if (!navigator.clipboard) return;
  const prev = button.textContent;
  navigator.clipboard.writeText(text).then(() => {
    button.textContent = "Copied";
    setTimeout(() => { button.textContent = prev; }, 1200);
  }).catch(() => {});
}

function wire() {
  $("chip-search").addEventListener("input", renderChips);
  $("reg-search").addEventListener("input", renderRegisterList);
  for (const btn of $("rail-filters").querySelectorAll("button")) {
    btn.addEventListener("click", () => {
      state.filter = btn.dataset.filter;
      for (const b of $("rail-filters").querySelectorAll("button")) {
        b.setAttribute("aria-pressed", String(b === btn));
      }
      renderChips();
    });
  }
  for (const btn of $("pdf-zoom").querySelectorAll("button")) {
    btn.addEventListener("click", () => { state.zoom = btn.dataset.zoom; applyZoom(); });
  }
  for (const tab of $("tabs").querySelectorAll("button")) {
    tab.addEventListener("click", () => { state.file = tab.dataset.file; renderCode(); });
  }
  $("pg-prev").addEventListener("click", () => showPage(state.page - 1));
  $("pg-next").addEventListener("click", () => showPage(state.page + 1));
  $("pg-num").addEventListener("change", () => showPage(parseInt($("pg-num").value, 10)));
  $("btn-new-driver").addEventListener("click", () => openIntake(null).catch((e) => logLine(String(e.message || e), "fail")));
  $("btn-recompile").addEventListener("click", () => {
    if (state.chip) openIntake(state.chip.chip_id).catch((e) => logLine(String(e.message || e), "fail"));
  });
  $("btn-cargo-one").addEventListener("click", () => runCargo("chip"));
  $("btn-cargo-all").addEventListener("click", () => runCargo("all"));
  $("btn-download").addEventListener("click", () => {
    if (!state.chip) return;
    window.location.href = "/api/chips/" + encodeURIComponent(state.chip.chip_id) + "/download";
  });
  $("btn-copy-code").addEventListener("click", () => copyText(state.editingIr ? $("ir-editor").value : activeFileText(), $("btn-copy-code")));
  $("btn-edit-ir").addEventListener("click", () => setEditMode(true));
  $("btn-cancel-ir").addEventListener("click", () => setEditMode(false));
  $("btn-rebuild-ir").addEventListener("click", () => rebuildEditedIr());
  $("insp-close-btn").addEventListener("click", () => {
    state.selectedReg = null;
    $("reg-inspector").hidden = true;
    renderRegisterList();
  });
  $("insp-reset-btn").addEventListener("click", () => {
    if (state.selectedReg) renderInspector(state.selectedReg);
  });
  $("insp-copy-rust").addEventListener("click", () => copyText($("insp-rust").textContent || "", $("insp-copy-rust")));
  $("lp-go-robotics").addEventListener("click", () => { state.file = "robotics.sim"; renderCode(); });
  $("lp-go-regs").addEventListener("click", () => { state.file = "src/regs.rs"; renderCode(); });
  $("lp-go-edit").addEventListener("click", () => { state.file = "ir.json"; renderCode(); setEditMode(true); });
  $("sim-toggle").addEventListener("click", () => {
    state.simRunning = !state.simRunning;
    $("sim-toggle").textContent = state.simRunning ? "Pause Loop" : "Resume Loop";
    syncRoboticsTimer();
  });
  $("sim-handshake").addEventListener("click", () => {
    if (!state.registers.length) return;
    appendSimLog("--- Running verify_chip_id() & init() bus sequence ---");
    stepRoboticsSim(state.registers[state.registers.length - 1]);
    stepRoboticsSim(state.registers[0]);
  });
  $("sim-load").addEventListener("input", () => {
    $("sim-load-val").textContent = $("sim-load").value + "%";
    stepRoboticsSim(state.registers[0]);
  });
  for (const tab of $("intake-tabs").querySelectorAll("button")) {
    tab.addEventListener("click", () => setIntakeTab(tab.dataset.source));
  }
  $("intake-close").addEventListener("click", () => $("intake").close());
  $("intake-cancel").addEventListener("click", () => $("intake").close());
  $("pdf-file").addEventListener("change", (e) => uploadPdfFile(e.target.files && e.target.files[0]));
  const dz = $("pdf-dropzone");
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (file) uploadPdfFile(file);
  });
  $("btn-fetch-url").addEventListener("click", () => stageFromUrl());
  $("btn-stage-corpus").addEventListener("click", () => stageFromCorpus(null));
  $("intake-compile").addEventListener("click", () => submitStagedCompile());
  $("btn-demo").addEventListener("click", () => openConfirm(false).catch((e) => logLine(String(e.message || e), "fail")));
  $("btn-demo-heal").addEventListener("click", () => openConfirm(true).catch((e) => logLine(String(e.message || e), "fail")));
  $("confirm-cancel").addEventListener("click", () => { pendingCompile = null; $("confirm").close(); });
  $("confirm-go").addEventListener("click", confirmCompile);
  $("btn-proof").addEventListener("click", () => openProof().catch((e) => logLine(String(e.message || e), "fail")));
  $("proof-close").addEventListener("click", () => $("proof").close());
  $("drawer-toggle").addEventListener("click", () => $("drawer").classList.toggle("collapsed"));
  $("pdf-img").addEventListener("error", () => {
    if (!state.chip) return;
    $("pdf-img").hidden = true;
    const empty = $("pdf-empty");
    empty.hidden = false;
    empty.replaceChildren(el("p", "", "Page " + state.page + " could not be rendered."));
  });
  document.addEventListener("keydown", (e) => {
    if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement || e.target instanceof HTMLSelectElement) return;
    if (e.key === "ArrowLeft") showPage(state.page - 1);
    if (e.key === "ArrowRight") showPage(state.page + 1);
  });
}

wire();
refreshBudget().catch((e) => logLine(String(e.message || e), "fail"));
loadChips().catch((e) => logLine(String(e.message || e), "fail"));
