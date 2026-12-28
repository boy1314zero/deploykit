/* DeployKit 前端 · 启动入口 */
(async function init() {
  bindEvents();
  setAuth("key");
  try {
    const res = await fetch("/api/state?since=0");
    const st = await res.json();
    if (st.default_key && !$("keyPath").value) $("keyPath").value = st.default_key;
    if (st.profiles.length === 0) {
      $("saveProfile").checked = false;
    }
    render(st);
  } catch (e) { /* ignore */ }
  poll();
})();
