"use strict";

const prompt = document.getElementById("install-prompt");
const copyButton = document.getElementById("copy-prompt");
const copyStatus = document.getElementById("copy-status");

if (prompt && copyButton && copyStatus) {
  copyButton.hidden = false;
  copyButton.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(prompt.textContent.trim());
      copyStatus.textContent = "已复制，可以发给 Codex。";
    } catch {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(prompt);
      selection.removeAllRanges();
      selection.addRange(range);
      copyStatus.textContent = "请复制已选中的安装提示。";
    }
  });
}

// Anonymous release metadata only. School authentication stays in the local client.
async function readLatestRelease() {
  const status = document.getElementById("latest-status");
  if (!status) return;
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 4500);
  try {
    const response = await fetch("https://api.github.com/repos/vg188/buct-pan/releases/latest", {
      headers: { Accept: "application/vnd.github+json" },
      credentials: "omit",
      referrerPolicy: "no-referrer",
      signal: controller.signal,
    });
    if (!response.ok) throw new Error("Release metadata unavailable");
    const release = await response.json();
    if (release.draft || release.prerelease ||
        !/^v\d+\.\d+\.\d+$/.test(release.tag_name) ||
        !Array.isArray(release.assets) ||
        !release.assets.some((asset) => asset.name === "buct-pan.zip")) {
      throw new Error("Release is not installable");
    }
    status.textContent = `GitHub 最新发布：${release.tag_name}`;
    if (prompt) {
      prompt.textContent = `请从 GitHub 仓库 vg188/buct-pan 的 ${release.tag_name} 标签安装 skills/buct-pan 这个 skill，并告诉我如何调用 $buct-pan。`;
    }
  } catch {
    status.textContent = "最新版本以 GitHub 发布页为准。";
  } finally {
    window.clearTimeout(timeout);
  }
}

readLatestRelease();
