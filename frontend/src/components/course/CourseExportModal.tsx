import { useMemo, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Check, Download, Loader2 } from "lucide-react";

import { apiClient, getApiErrorMessage } from "../../api/client";
import type { ExportOptions, ExportPreviewData } from "../../api/generated/model";
import type { ApiResponse } from "../../api/types";
import { downloadCoursePackage } from "../../lib/coursePackage";
import { cn } from "../../lib/utils";
import { Button } from "../ui/Button";
import { useToast } from "../ui/Toast";
import { CourseOperationModal } from "./CourseOperationModal";

const DEFAULT_EXPORT_OPTIONS: Required<ExportOptions> = {
  include_raw_files: false,
  include_raw_markdowns: true,
  include_knowledge_docs: true,
  include_chat_history: true,
  include_exam_history: true,
  include_profile: true,
};

type ExportOptionKey = keyof Required<ExportOptions>;

interface CourseExportModalProps {
  courseId: string;
  onClose: () => void;
}

async function fetchExportPreview(course: string): Promise<ExportPreviewData> {
  const response = await apiClient<ApiResponse<ExportPreviewData>>({
    method: "POST",
    url: `/api/v1/courses/${encodeURIComponent(course)}/export/preview`,
    data: DEFAULT_EXPORT_OPTIONS,
  });
  if (!response.data) {
    throw new Error("导出预览为空");
  }
  return response.data;
}

export function CourseExportModal({ courseId, onClose }: CourseExportModalProps) {
  const [options, setOptions] = useState<Required<ExportOptions>>(DEFAULT_EXPORT_OPTIONS);
  const { toast } = useToast();

  const previewQuery = useQuery({
    queryKey: ["course-export-preview", courseId],
    queryFn: () => fetchExportPreview(courseId),
  });

  const exportMutation = useMutation({
    mutationFn: () => downloadCoursePackage(courseId, options),
    onSuccess: () => {
      toast({
        title: "导出已开始",
        description: "浏览器正在下载 .atmx 课程包。",
        variant: "success",
      });
      onClose();
    },
  });

  const stats = previewQuery.data?.stats;
  const optionRows = useMemo(
    () => [
      {
        key: "include_raw_markdowns" as const,
        title: "资料解析缓存",
        description: "资料记录、解析正文、图片与检索切片，不含原始上传文件",
      },
      {
        key: "include_knowledge_docs" as const,
        title: "知识文档与构建计划",
        description: "章节正文、封面与已确认方案；方案可能包含学习目标等个人输入",
      },
      {
        key: "include_exam_history" as const,
        title: "题库与考试记录",
        description: "题目模板与已生成试卷",
      },
      {
        key: "include_chat_history" as const,
        title: "对话记录",
        description: "课程内历史会话与消息，可能包含方案和诊断信息",
      },
      {
        key: "include_profile" as const,
        title: "学习画像",
        description: "课程画像、知识点掌握度与复习状态；同时关闭对话和画像时移除方案中的诊断答案",
      },
    ],
    [],
  );

  const canExport = Boolean(stats) && !previewQuery.isLoading && !exportMutation.isPending;

  const toggleOption = (key: ExportOptionKey) => {
    setOptions((current) => ({ ...current, [key]: !current[key] }));
  };

  return (
    <CourseOperationModal
      eyebrow="课程导出"
      title="导出课程"
      description={
        previewQuery.data?.course_name
          ? `将「${previewQuery.data.course_name}」打包为可迁移的 .atmx 课程包。`
          : "正在读取课程内容，稍后即可选择需要打包的范围。"
      }
      icon={Download}
      tone="blue"
      onClose={onClose}
      className="max-w-[720px]"
      sidebar={
        <div className="text-sm leading-6 text-slate-500 dark:text-slate-400">
          核心课程结构会自动包含，临时索引和运行状态不会写入课程包。
        </div>
      }
      footer={
        <div className="flex justify-end gap-2">
          <Button type="button" variant="ghost" onClick={onClose} className="rounded-md text-slate-500 hover:text-slate-900">
            取消
          </Button>
          <Button
            type="button"
            onClick={() => exportMutation.mutate()}
            disabled={!canExport}
            className="rounded-md bg-slate-950 px-4 text-white shadow-none hover:bg-slate-800 hover:shadow-none dark:bg-slate-100 dark:text-slate-950 dark:hover:bg-white"
          >
            {exportMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
            导出 .atmx
          </Button>
        </div>
      }
    >
      {previewQuery.isLoading ? (
        <div className="space-y-3">
          <div>
            <div className="h-5 w-32 animate-pulse rounded bg-slate-100 dark:bg-slate-800" />
            <div className="mt-2 h-4 w-80 max-w-full animate-pulse rounded bg-slate-100 dark:bg-slate-800" />
          </div>
          {[0, 1, 2, 3].map((item) => (
            <div key={item} className="flex items-center gap-3 rounded-md px-2 py-3">
              <div className="h-5 w-5 animate-pulse rounded bg-slate-100 dark:bg-slate-800" />
              <div className="min-w-0 flex-1">
                <div className="h-4 w-36 animate-pulse rounded bg-slate-100 dark:bg-slate-800" />
                <div className="mt-2 h-3 w-64 max-w-full animate-pulse rounded bg-slate-100 dark:bg-slate-800" />
              </div>
            </div>
          ))}
        </div>
      ) : stats ? (
        <div className="space-y-4">
          <section>
            <h3 className="text-sm font-semibold text-slate-950 dark:text-slate-50">打包内容</h3>
            <p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">
              选择需要随课程迁移的学习上下文。
            </p>
          </section>

          <section className="space-y-1">
            {optionRows.map((row) => {
              const checked = options[row.key];
              return (
                <label
                  key={row.key}
                  className={cn(
                    "group relative flex cursor-pointer items-start gap-3 rounded-md px-2.5 py-3 transition hover:bg-slate-50 dark:hover:bg-slate-900/60",
                    checked
                      ? "text-slate-950 dark:text-slate-50"
                      : "text-slate-500 dark:text-slate-500",
                  )}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => toggleOption(row.key)}
                    className="peer sr-only"
                  />
                  <span
                    aria-hidden="true"
                    className={cn(
                      "mt-1 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition",
                      checked
                        ? "border-slate-950 bg-slate-950 text-white dark:border-slate-100 dark:bg-slate-100 dark:text-slate-950"
                        : "border-slate-300 bg-white text-transparent group-hover:border-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:group-hover:border-slate-500",
                      )}
                  >
                    <Check className="h-3 w-3" />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="flex items-start justify-between gap-3">
                      <span className="text-sm font-semibold text-slate-950 dark:text-slate-50">{row.title}</span>
                    </span>
                    <span className="mt-1 block text-xs leading-5 text-slate-500 dark:text-slate-400">{row.description}</span>
                  </span>
                </label>
              );
            })}
          </section>
        </div>
      ) : (
        <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm leading-6 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300">
          {getApiErrorMessage(previewQuery.error, "导出预览加载失败")}
        </div>
      )}

      {exportMutation.isError ? (
        <div className="mt-4 rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm leading-6 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300">
          {getApiErrorMessage(exportMutation.error, "导出失败，请重试")}
        </div>
      ) : null}
    </CourseOperationModal>
  );
}
