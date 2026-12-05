import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("failed builds expose only saved chapter content as unpublished previews", async () => {
  const server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    configFile: false,
    logLevel: "silent",
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false },
  });
  try {
    const { FailedBuildPreview } = await server.ssrLoadModule("/src/components/knowledge-docs/FailedBuildPreview.tsx");
    assert.equal(renderToStaticMarkup(createElement(FailedBuildPreview, { previews: [] })), "");
    const html = renderToStaticMarkup(createElement(FailedBuildPreview, {
      courseId: "course-test",
      previews: [
        { chapter_index: 1, title: "方程", status: "failed", word_count: 20, excerpt: "# 方程\n\n已经生成的正文。" },
        { chapter_index: 2, title: "未生成", status: "failed", word_count: 0, excerpt: "生成失败。" },
      ],
    }));
    assert.match(html, /查看本次已生成的章节预览（1）/);
    assert.match(html, /尚未发布/);
    assert.match(html, /已经生成的正文/);
    assert.doesNotMatch(html, /第 2 章/);
  } finally {
    await server.close();
  }
});
