// Forward the chooser's WebDAV request to this box's fixed file origin.
const appHost = String(ctx.params.appDomain).toLowerCase();
const boxHost = String(ctx.params.boxDomain).toLowerCase();
const host = String(ctx.request.host).split(":")[0].toLowerCase();
const method = String(ctx.request.method).toUpperCase();
const prefix = "/__lazycat_file_bridge/";
if (!ctx.safe_uid || host !== appHost || !appHost.endsWith("." + boxHost)) {
  ctx.response.send(403, "Invalid file bridge origin");
  return;
}
if (!["GET", "HEAD", "PUT"].includes(method)) {
  ctx.response.send(405, "Unsupported file operation");
  return;
}
const path = String(ctx.request.path);
if (!path.startsWith(prefix)) {
  ctx.response.send(400, "Invalid file path");
  return;
}
const relative = path.slice(prefix.length);
try {
  if (decodeURIComponent(relative).split(/[\\/]/).some(segment => segment === "." || segment === "..")) {
    ctx.response.send(400, "Invalid file path");
    return;
  }
} catch {
  ctx.response.send(400, "Invalid file path encoding");
  return;
}
ctx.headers.del("Origin");
ctx.headers.del("Referer");
ctx.headers.del("Authorization");
ctx.proxy.to("https://file." + boxHost, {
  path: "/files/home/" + relative,
  query: ctx.request.raw_query,
  use_target_host: true,
  timeout_ms: 120000,
  on_fail: "error",
});
