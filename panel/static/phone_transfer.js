(() => {
  const dialog = document.getElementById("phone-transfer-dialog");
  const open = document.getElementById("phone-transfer-open");
  if (!dialog || !open) return;
  const status = document.getElementById("phone-transfer-status");
  const qr = document.getElementById("phone-transfer-qr");
  const image = qr.querySelector("img");
  const retry = document.getElementById("phone-transfer-retry");
  const adapter = document.getElementById("phone-transfer-adapter");
  const ip = document.getElementById("phone-transfer-ip");
  const pair = document.getElementById("phone-sync-pair");
  const revoke = document.getElementById("phone-sync-revoke");
  let session;
  let timer;
  let mode = "transfer";

  function endpoint(kind) {
    return kind === "sync" ? dialog.dataset.syncUrl : dialog.dataset.url;
  }

  function params(action, id) {
    return new URLSearchParams({ action, session: id, token: dialog.dataset.token, ip: ip.value });
  }
  async function send(action, id, kind = mode) {
    const response = await fetch(endpoint(kind), { method: "POST", body: params(action, id) });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "连接中断，请重试。");
    return data;
  }
  function finish(message, again) {
    clearTimeout(timer);
    qr.hidden = true;
    image.removeAttribute("src");
    status.textContent = message;
    retry.hidden = !again;
  }
  function cancel() {
    if (session) navigator.sendBeacon(endpoint(mode), params("cancel", session));
    session = undefined;
    clearTimeout(timer);
  }
  async function poll(id, deadline) {
    if (id !== session) return;
    try {
      const data = await send("state", id);
      if (id !== session) return;
      if (data.state === "paired") {
        showPair(true);
        finish("手机已配对。两台设备在同一局域网时，手机打开 Evo 会自动同步。", false);
        return;
      }
      if (data.state === "sent") {
        finish("已发送，请在手机上查看导入结果。", true);
        return;
      }
      const remaining = Math.ceil((deadline - Date.now()) / 1000);
      if (data.state !== "waiting" || remaining <= 0) {
        finish("二维码已失效，请重新生成。手机扫了却连不上的话，看看手机和电脑是不是连着同一个 Wi-Fi，或者 Windows 防火墙有没有拦住 Evo。", true);
        return;
      }
      timer = setTimeout(() => poll(id, deadline), 1000);
    } catch {
      if (id === session) finish("连接中断，请重新生成二维码。", true);
    }
  }
  async function start(loadAdapters = false, kind = mode) {
    cancel();
    mode = kind;
    const id = crypto.randomUUID();
    session = id;
    finish("正在生成二维码…", false);
    ip.disabled = true;
    try {
      if (loadAdapters) {
        const { interfaces } = await send("interfaces", id, "transfer");
        if (id !== session) return;
        ip.replaceChildren(...interfaces.map(({ ip, name }) => new Option(name + " · " + ip, ip)));
        adapter.hidden = interfaces.length <= 1;
      }
      const { image: source, seconds } = await send("start", id);
      if (id !== session) {
        navigator.sendBeacon(endpoint(kind), params("cancel", id));
        return;
      }
      image.src = source;
      qr.hidden = false;
      status.textContent = (kind === "sync" ? "等待手机扫码配对" : "等待手机扫码")
        + " · 二维码 " + (seconds / 60) + " 分钟内有效";
      poll(id, Date.now() + seconds * 1000);
    } catch (error) {
      if (id === session) finish(error.message, true);
    } finally {
      if (id === session) ip.disabled = false;
    }
  }
  function showPair(paired) {
    pair.hidden = paired;
    revoke.hidden = !paired;
  }

  open.onclick = () => {
    dialog.showModal();
    adapter.hidden = true;
    start(true, "transfer");
    const id = session;
    send("state", id, "sync").then(({ state }) => {
      if (id === session) showPair(state === "paired");
    }).catch(() => {});
  };
  pair.onclick = () => start(ip.options.length === 0, "sync");
  revoke.onclick = async () => {
    if (!window.confirm("解除配对后，手机将停止接收这台电脑的新战绩。继续吗？")) return;
    cancel();
    try {
      await send("revoke", crypto.randomUUID(), "sync");
      showPair(false);
      if (mode === "sync") finish("已解除配对。", false);
    } catch (error) {
      status.textContent = error.message;
    }
  };
  retry.onclick = () => start(ip.options.length === 0);
  ip.onchange = () => start();
  dialog.addEventListener("close", cancel);
  window.addEventListener("pagehide", cancel);
})();
