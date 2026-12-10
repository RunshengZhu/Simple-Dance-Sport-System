// AI 助手浏览器 bundle 构建：esbuild 打包官方 pi-web-ui 组件 + pi-agent-core。
// 用法：node build.mjs [entry] [outfile]
// 产物：webapp/server/static/ai-ui.bundle.js + ai-ui.css（app.css 原样拷贝）
import esbuild from "esbuild";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const nm = (p) => path.join(root, "..", "node_modules", p);
const OUT_DIR = path.join(root, "..", "..", "webapp", "server", "static");

const piPaths = {
  name: "pi-pkg-paths",
  setup(build) {
    // pi-ai 裸名 → shim（保留数据/工具层，stub 掉 provider SDK 执行路径）
    build.onResolve({ filter: /^@mariozechner\/pi-ai$/ }, () => ({ path: path.join(root, "pi-ai-shim.js") }));
    // 带子路径的 pi-ai / pi-web-ui / mini-lit → 真实文件（绕 exports 子路径锁）
    build.onResolve({ filter: /^@mariozechner\/(pi-ai|pi-web-ui|mini-lit)\/.*$/ }, (args) => {
      const direct = nm(args.path);
      if (fs.existsSync(direct)) return { path: direct };
      // exports 映射常见前缀（如 pi-web-ui/app.css → dist/app.css）
      const underDist = nm(args.path.replace(/\/([^/]+)$/, "/dist/$1"));
      if (fs.existsSync(underDist)) return { path: underDist };
      return { path: direct };
    });
    build.onResolve({ filter: /^@opentelemetry\/api$/ }, () => ({ path: path.join(root, "stub-otel.js") }));
    build.onResolve({ filter: /^process$/ }, () => ({ path: path.join(root, "stub-process.js") }));
    // 附件解析类依赖 stub（侧边栏关闭 attachments）
    build.onResolve({ filter: /^(docx-preview|pdfjs-dist|jszip|xlsx|@lmstudio\/sdk|ollama)$/ }, () => ({
      path: path.join(root, "stub-npm.js"),
    }));
  },
};

const entry = process.argv[2] || path.join(root, "entry.js");
const outfile = process.argv[3] || path.join(OUT_DIR, "ai-ui.bundle.js");

const result = await esbuild.build({
  entryPoints: [entry],
  bundle: true,
  format: "esm",
  minify: true,
  outfile,
  plugins: [piPaths],
  metafile: true,
  logLevel: "info",
});

// app.css 随包更新：官方组件渲染到 light DOM，样式在独立 iframe 文档（/static/ai-frame.html）中
// 文档级引入，天然与宿主页隔离。剔除 KaTeX @font-face（字体文件不随 pi-web-ui 发布，避免 404）。
const cssSrc = nm("@mariozechner/pi-web-ui/dist/app.css");
const cssDst = path.join(OUT_DIR, "ai-ui.css");
const css = fs.readFileSync(cssSrc, "utf-8").replace(/@font-face\s*\{[^}]*url\(fonts\/[^}]*\}/g, "");
fs.writeFileSync(cssDst, css);

const kb = (result.metafile) ? Math.round(fs.statSync(outfile).size / 1024) : 0;
console.log("[build] bundle %d KB → %s；css → %s", kb, outfile, cssDst);
