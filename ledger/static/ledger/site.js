"use strict";

// Previously shared links carried the invitation after a hash.
if (document.querySelector("[data-registration-entry]")) {
  const openLegacyLink = () => {
    const code = location.hash.slice(1).split(/[?&]/, 1)[0];
    if (!/^[a-f0-9]{24}\.[A-Za-z0-9_-]{32}$/.test(code)) return;
    const url = new URL(location.href);
    url.hash = "";
    url.searchParams.set("invite", code);
    location.replace(url.href);
  };
  openLegacyLink();
  window.addEventListener("hashchange", openLegacyLink);
}

for (const button of document.querySelectorAll("[data-copy-registration]")) {
  const link = button.parentElement.querySelector("a");
  const status = button.parentElement.querySelector('[role="status"]');
  button.hidden = false;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(link.href);
      status.textContent = "已复制";
    } catch {
      status.textContent = "请长按或右键点击上方链接，选择复制链接。";
      const range = document.createRange();
      range.selectNodeContents(link);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    }
  });
}

const setupForm = document.querySelector("[data-setup-password]");
if (setupForm) {
  const updateLink = () => {
    const code = location.hash.slice(1);
    const reference = setupForm.elements.reference;
    const token = setupForm.elements.token;
    if (/^[a-f0-9]{24}\.[A-Za-z0-9_-]{32}$/.test(code)) {
      history.replaceState(null, "", location.pathname + location.search);
      [reference.value, token.value] = code.split(".");
    }
    const ready = Boolean(reference.value && token.value);
    setupForm.querySelector("#setup-link-error").hidden = ready;
    setupForm.querySelector("button").disabled = !ready;
  };
  updateLink();
  window.addEventListener("hashchange", updateLink);
}

const claim = document.querySelector(".claim-form");
if (claim) {
  const task = claim.querySelector('select[name="task"]');
  const estimate = claim.querySelector("#estimate");
  const values = JSON.parse(claim.querySelector("#estimates").textContent);
  const conditional = ["attendees", "representative", "original_claim"];
  const refresh = () => {
    for (const name of conditional) {
      const row = claim.querySelector('[data-field="' + name + '"]');
      if (!row) continue;
      const active = name === "original_claim" ? task.value === "upgrade" : task.value === "group";
      row.hidden = !active;
      for (const input of row.querySelectorAll("input,select")) input.disabled = !active;
    }
    const current = values[task.value];
    const unit = task.value === "service" ? " / 半小时" : "";
    estimate.textContent = current
      ? current.category + " 类 · 基准 " + current.score + " 分" + unit + "。最终入账按任务额度和审核结果核定。"
      : "";
  };
  task.addEventListener("change", refresh);
  refresh();

  const status = claim.querySelector(".upload-status");
  let sending = false;
  claim.addEventListener("submit", (event) => {
    if (sending) {
      event.preventDefault();
      return;
    }
    if (!claim.querySelector('input[type="file"]').files.length) return;
    event.preventDefault();
    const body = new FormData(claim, event.submitter);
    const request = new XMLHttpRequest();
    const reset = (message) => {
      sending = false;
      status.textContent = message;
      for (const button of claim.querySelectorAll("button")) button.disabled = false;
    };
    sending = true;
    status.hidden = false;
    status.setAttribute("role", "status");
    status.textContent = "正在上传证明文件。";
    for (const button of claim.querySelectorAll("button")) button.disabled = true;
    request.upload.addEventListener("progress", (progress) => {
      if (progress.lengthComputable) status.textContent = "已上传 " + Math.round(progress.loaded / progress.total * 100) + "%";
    });
    request.addEventListener("load", () => {
      if (request.status === 200 && request.responseURL !== location.href) {
        location.assign(request.responseURL);
      } else if (request.status === 200) {
        const result = new DOMParser().parseFromString(request.responseText, "text/html");
        const errors = [...result.querySelectorAll(".errorlist li")].map((row) => row.textContent);
        reset(errors.length ? errors.join(" ") : "申报未保存。请核对表单后重试。");
      } else {
        reset("上传未完成。请检查附件大小及登录状态后重试。");
      }
    });
    request.addEventListener("error", () => reset("网络中断。可保留当前表单并重试。"));
    request.open("POST", location.href);
    request.send(body);
  });
}
