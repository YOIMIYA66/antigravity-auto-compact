#!/usr/bin/env node
import { spawn, spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const scriptPath = path.join(scriptDir, "settings_mcp.py");

const candidates = [];
const envPython = process.env.AUTO_COMPACT_PYTHON;
if (envPython && envPython.trim()) {
  candidates.push({ cmd: envPython.trim(), prefix: [] });
}
if (process.platform === "win32") {
  candidates.push({ cmd: "python", prefix: [] });
  candidates.push({ cmd: "py", prefix: ["-3"] });
  candidates.push({ cmd: "python3", prefix: [] });
} else {
  candidates.push({ cmd: "python3", prefix: [] });
  candidates.push({ cmd: "python", prefix: [] });
}

function works(candidate) {
  try {
    const res = spawnSync(
      candidate.cmd,
      [...candidate.prefix, "-c", "import sys; print(sys.version_info[0])"],
      { encoding: "utf8", timeout: 4000, windowsHide: true }
    );
    return !res.error && res.status === 0 && String(res.stdout || "").trim() === "3";
  } catch {
    return false;
  }
}

const chosen = candidates.find(works);
if (!chosen) {
  process.stderr.write(
    "[auto-compact] No working Python 3 interpreter found. Install Python 3 or set AUTO_COMPACT_PYTHON.\n"
  );
  process.exit(1);
}

const child = spawn(chosen.cmd, [...chosen.prefix, "-u", scriptPath], {
  stdio: "inherit",
  windowsHide: false,
});

for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    try {
      child.kill(sig);
    } catch {
      // child already gone
    }
  });
}

child.on("error", (err) => {
  process.stderr.write(`[auto-compact] Failed to start Python 3: ${err.message}\n`);
  process.exit(1);
});

child.on("exit", (code) => {
  process.exit(code ?? 1);
});
