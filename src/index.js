import { Container, getContainer } from "@cloudflare/containers";

export class PdfKitContainer extends Container {
  defaultPort = 8000;   // the port uvicorn listens on inside the container
  sleepAfter = "10m";   // stop the container when idle (saves cost)
  envVars = {
    // EDIT THIS: your website origin(s), comma separated, no paths, no trailing slash
    ALLOWED_ORIGINS: "https://easypdf.website,https://www.easypdf.website,https://easypdf.co.in,https://www.easypdf.co.in",
    MAX_UPLOAD_MB: "25",
  };
}

export default {
  async fetch(request, env) {
    // One shared container instance handles all requests
    return getContainer(env.PDFKIT).fetch(request);
  },
};
