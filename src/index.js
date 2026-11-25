import { Container, getContainer } from "@cloudflare/containers";

const MAX_UPLOAD_BYTES = 26 * 1024 * 1024; // 25 MB file + multipart overhead

export class PdfKitContainer extends Container {
  defaultPort = 8000;   // the port uvicorn listens on inside the container
  sleepAfter = "10m";   // stop the container when idle (saves cost)

  constructor(ctx, env) {
    super(ctx, env);
    this.envVars = {
      // EDIT THIS: your website origin(s), comma separated, no paths, no trailing slash
      ALLOWED_ORIGINS: "https://easypdf.website,https://www.easypdf.website,https://easypdf.co.in,https://www.easypdf.co.in",
      MAX_UPLOAD_MB: "25",
      // Set with:  npx wrangler secret put PROXY_SECRET
      PROXY_SECRET: env.PROXY_SECRET || "",
    };
  }
}

const json = (status, detail) =>
  new Response(JSON.stringify({ detail }), { status, headers: { "content-type": "application/json", "cache-control": "no-store" } });

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // Only the routes the site really uses reach the container (no /docs, no /openapi.json, nothing else)
    const isApi = url.pathname.startsWith("/api/");
    const isHealth = url.pathname === "/health";
    if (!isApi && !isHealth) return json(404, "Not found.");
    if (request.method === "POST" && Number(request.headers.get("content-length") || 0) > MAX_UPLOAD_BYTES) {
      return json(413, "File too large (max 25 MB).");     // rejected here, so the container is not even started
    }

    // Tell the container who the visitor really is, and prove the message came from this Worker.
    // Anything the visitor sent under these names is thrown away first.
    const headers = new Headers(request.headers);
    headers.delete("x-client-ip");
    headers.delete("x-proxy-secret");
    headers.set("x-client-ip", request.headers.get("cf-connecting-ip") || "");
    if (env.PROXY_SECRET) headers.set("x-proxy-secret", env.PROXY_SECRET);

    return getContainer(env.PDFKIT).fetch(new Request(request, { headers }));
  },
};
