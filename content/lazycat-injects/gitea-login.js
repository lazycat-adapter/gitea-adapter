// Bind the account to the authenticated LazyCat user's ctx.persist namespace.
(async () => {
  if (window !== window.top || location.pathname !== "/user/login" || !ctx.safe_uid || !ctx.persist) return;
  if (document.readyState === "loading") {
    await new Promise(resolve => document.addEventListener("DOMContentLoaded", resolve, {once: true}));
  }
  const form = document.querySelector('form[action="/user/login"][method="post"]');
  const user = form?.querySelector('input#user_name[name="user_name"]');
  const pass = form?.querySelector('input#password[name="password"][type="password"]');
  if (!user || !pass || form.dataset.lazycatLogin) return;
  form.dataset.lazycatLogin = "1";

  const key = "gitea.local-login.v1";
  // Only a retry guard is kept in tab storage. Passwords live in ctx.persist.
  const attempted = key + ".attempted." + ctx.safe_uid;
  const en = !document.documentElement.lang.toLowerCase().startsWith("zh");
  const label = (cn, english) => en ? english : cn;
  const status = document.createElement("p");
  status.setAttribute("role", "status");
  const controls = document.createElement("div");
  form.append(controls, status);
  function button(title, action) {
    const element = document.createElement("button");
    element.type = "button";
    element.className = "ui button";
    element.textContent = title;
    element.addEventListener("click", action);
    controls.append(element);
    return element;
  }

  let busy = false;
  let saved;
  async function signIn(credential, learn) {
    if (busy) return;
    if (learn && !form.reportValidity()) return;
    busy = true;
    try {
      sessionStorage.setItem(attempted, "1");
      const fields = new URLSearchParams(new FormData(form));
      fields.set("user_name", credential.username);
      fields.set("password", credential.password);
      // The native remember token is issued after the final challenge. This
      // also provides remembered sessions for LDAP, admins and MFA accounts.
      fields.set("remember", "on");
      const result = await fetch("/user/login", {
        method: "POST", mode: "same-origin", credentials: "same-origin",
        cache: "no-store", body: fields,
      });
      if (!result.ok || !result.redirected) throw new Error();
      const destination = new URL(result.url);
      if (destination.origin !== location.origin) throw new Error();
      // On MFA, continue the original Gitea challenge. The password stays in
      // this call's memory and is discarded when the login page unloads.
      if (learn && !["/user/two_factor", "/user/webauthn"].includes(destination.pathname)) {
        try {
          // A redirect alone does not prove a successful login. Verify the
          // server-rendered, signed-in identity on the fixed profile endpoint.
          const profile = await fetch("/user/settings", {
            credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store",
          });
          if (profile.ok) {
            const html = new DOMParser().parseFromString(await profile.text(), "text/html");
            const menu = html.querySelector("#navbar [data-signed-in-username]");
            const name = menu?.dataset.signedInUsername;
            // Gitea disables its profile name field on LDAP and other external
            // accounts. Require both native controls before learning anything.
            const field = html.querySelector('form[action="/user/settings"] #username[name="name"]:enabled');
            const account = credential.username.toLowerCase();
            const email = html.querySelector("#signed-user-email")?.textContent.trim().toLowerCase();
            if (name && field?.value === name && menu.querySelector('a[href="/user/settings"]') &&
                !menu.querySelector('.navbar-admin-badge, a[href="/-/admin"]') &&
                name.toLowerCase() !== "root" && [name.toLowerCase(), email].includes(account)) {
              await ctx.persist.set(key, {username: name, password: credential.password});
            }
          }
        } catch {
          // The native session is already established and remains usable
          // even if the profile cannot be verified or storage is unavailable.
        }
      }
      document.cookie = "lzc_gitea_signed_out=; Max-Age=0; Path=/user/login; Secure; SameSite=Lax";
      location.assign(destination.href);
    } catch {
      status.textContent = label("未能完成登录。请检查凭据，或使用 Gitea 原有的登录按钮。",
        "Sign-in did not complete. Check your credentials or use the Gitea sign-in button.");
    } finally {
      busy = false;
    }
  }

  const remember = button(label("记住个人账号并登录", "Remember personal account and sign in"), () =>
    signIn({username: user.value.trim(), password: pass.value}, true));
  remember.title = label("仅保存普通本地账号。LDAP、管理员和双重验证账号使用 Gitea 的记住会话。",
    "Only ordinary local credentials are saved. LDAP, administrators and two-factor accounts use Gitea's remembered session.");
  try { saved = await ctx.persist.get(key); } catch { return; }
  if (typeof saved?.username !== "string" || !saved.username ||
      typeof saved?.password !== "string" || !saved.password) return;
  const use = button(label("使用已记住的账号登录", "Sign in with saved account"), () => signIn(saved, false));
  const forget = button(label("忘记已保存的账号", "Forget saved account"), async () => {
    if (busy) return;
    try {
      await ctx.persist.del(key);
      saved = undefined;
      use.remove();
      forget.remove();
    } catch {
      status.textContent = label("清除失败，请重试。", "Could not forget the account. Try again.");
    }
  });
  const signedOut = document.cookie.split(";").some(cookie => cookie.trim() === "lzc_gitea_signed_out=1");
  if (!signedOut && !sessionStorage.getItem(attempted) && !user.value && !pass.value &&
      !document.querySelector(".flash-error") && form.isConnected) {
    await signIn(saved, false);
  }
})()
