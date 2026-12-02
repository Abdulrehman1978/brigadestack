import { execFile } from "node:child_process";
import { stat } from "node:fs/promises";
import { isAbsolute, join } from "node:path";
import { promisify } from "node:util";

const run = promisify(execFile);
const briefName = "BRIGADE-BRIEF.md";

async function readBrief(workspaceDir, deadlineAt) {
  const config = await stat(join(workspaceDir, ".brigade", "config.json"));
  const remainingMs = Math.floor(deadlineAt - performance.now());
  if (!config.isFile() || remainingMs <= 0) return "";

  const { stdout } = await run("brigade", ["work", "brief", "--target", workspaceDir], {
    timeout: remainingMs,
    killSignal: "SIGKILL",
    maxBuffer: 64 * 1024,
  });
  return stdout.split(/\r?\n/, 40).join("\n").trimEnd();
}

export default async function brigadeBrief(event) {
  if (event.type !== "agent" || event.action !== "bootstrap") return;

  const { workspaceDir, bootstrapFiles } = event.context ?? {};
  if (typeof workspaceDir !== "string" || !isAbsolute(workspaceDir) || !Array.isArray(bootstrapFiles)) return;

  const path = join(workspaceDir, briefName);
  const hasBrief = () => bootstrapFiles.some((file) => file?.path === path);
  if (hasBrief()) return;

  const timeoutMs = 5_000;
  const deadlineAt = performance.now() + timeoutMs;
  let timer;
  const deadline = new Promise((resolve) => {
    timer = setTimeout(() => resolve(""), timeoutMs);
  });

  try {
    const content = await Promise.race([readBrief(workspaceDir, deadlineAt), deadline]);
    if (content && !hasBrief()) {
      bootstrapFiles.push({ name: briefName, path, content, missing: false });
    }
  } catch {
    // Missing inputs and failed commands leave the bootstrap context untouched.
  } finally {
    clearTimeout(timer);
  }
}
