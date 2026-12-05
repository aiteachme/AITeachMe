import { ChevronDown } from "lucide-react";
import { MarkdownViewer } from "../ui/MarkdownViewer";
import type { BuildPreviewChapterPreview } from "./types";

interface Props {
  previews?: BuildPreviewChapterPreview[] | null;
  courseId?: string | null;
}

export function FailedBuildPreview({ previews, courseId }: Props) {
  const chapters = (previews ?? []).filter((chapter) =>
    Boolean(chapter.excerpt?.trim()) && (chapter.word_count ?? 0) > 0
  );
  if (chapters.length === 0) return null;

  return (
    <details className="group mb-3 rounded-xl border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
      <summary className="flex min-h-11 cursor-pointer items-center justify-between gap-3 px-4 py-3 text-sm font-medium text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 dark:text-slate-100">
        <span>查看本次已生成的章节预览（{chapters.length}）</span>
        <ChevronDown className="h-4 w-4 shrink-0 transition-transform group-open:rotate-180" aria-hidden="true" />
      </summary>
      <div className="space-y-3 border-t border-slate-100 px-4 pb-4 pt-3 dark:border-slate-800">
        <p className="text-sm leading-6 text-slate-600 dark:text-slate-400">
          这些是构建中保存的预览，可能不完整，尚未发布。继续尝试或重新构建后，预览可能被新内容替换。
        </p>
        {chapters.map((chapter) => (
          <details key={chapter.chapter_index} className="group/chapter rounded-lg border border-slate-200 dark:border-slate-700">
            <summary className="flex min-h-11 cursor-pointer items-center justify-between gap-3 px-4 py-3 text-sm font-medium text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 dark:text-slate-200">
              <span>第 {chapter.chapter_index} 章 · {chapter.title}</span>
              <ChevronDown className="h-4 w-4 shrink-0 transition-transform group-open/chapter:rotate-180" aria-hidden="true" />
            </summary>
            <div className="max-h-[55vh] overflow-auto border-t border-slate-100 px-4 py-4 dark:border-slate-800">
              <MarkdownViewer content={chapter.excerpt ?? ""} variant="document" assetCourse={courseId ?? undefined} />
            </div>
          </details>
        ))}
      </div>
    </details>
  );
}
