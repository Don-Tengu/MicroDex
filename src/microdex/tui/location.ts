import { execFile } from "node:child_process";

export function abbreviateHome(cwd: string): string {
  const home = process.env.HOME || process.env.USERPROFILE || "";
  if (!home) return cwd;
  if (cwd === home) return "~";
  const prefix = home.endsWith("/") ? home : `${home}/`;
  if (cwd.startsWith(prefix)) return `~/${cwd.slice(prefix.length)}`;
  return cwd;
}

/** Branch name, `detached`, or undefined when `cwd` is not a git work tree. */
export function readGitBranch(cwd: string): Promise<string | undefined> {
  return new Promise((resolve) => {
    execFile(
      "git",
      ["-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
      { timeout: 2000, encoding: "utf8" },
      (error, stdout) => {
        if (error) {
          resolve(undefined);
          return;
        }
        const name = String(stdout || "").trim();
        if (!name || name === "HEAD") resolve("detached");
        else resolve(name);
      },
    );
  });
}
