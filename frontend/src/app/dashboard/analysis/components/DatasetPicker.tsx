"use client";

import React, { useEffect, useRef, useState } from "react";
import {
  addDatasetToProject,
  listDatasets,
  type DatasetSummary,
  type DatasetUploadedFile,
} from "../../../lib/datasets-api";

interface DatasetPickerProps {
  projectId: number;
  existingDatasetIds: string[];
  onDatasetAdded: (file: DatasetUploadedFile) => void;
}

export default function DatasetPicker({
  projectId,
  existingDatasetIds,
  onDatasetAdded,
}: DatasetPickerProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [items, setItems] = useState<DatasetSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [open, setOpen] = useState(false);
  const [addingId, setAddingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    listDatasets()
      .then((data) => {
        if (alive) setItems(data.datasets.filter((d) => d.mode === "local"));
      })
      .catch((e) => {
        if (alive) setError(e instanceof Error ? e.message : "内置数据集加载失败");
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    const handleClick = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", handleClick);
    document.addEventListener("keydown", handleKey);
    return () => {
      document.removeEventListener("mousedown", handleClick);
      document.removeEventListener("keydown", handleKey);
    };
  }, [open]);

  const handleAdd = async (dataset: DatasetSummary) => {
    if (addingId || existingDatasetIds.includes(dataset.id)) return;
    setAddingId(dataset.id);
    setError(null);
    try {
      const file = await addDatasetToProject(dataset.id, projectId);
      onDatasetAdded(file);
    } catch (e) {
      setError(e instanceof Error ? e.message : "添加数据集失败");
    } finally {
      setAddingId(null);
    }
  };

  return (
    <div ref={rootRef} className="relative inline-block">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="inline-flex items-center gap-2 rounded-md px-3 py-1.5 text-[11px] font-semibold text-white transition-opacity hover:opacity-90"
        style={{ background: "linear-gradient(135deg, var(--clr-amber-dark), var(--clr-amber))" }}
      >
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <ellipse cx="12" cy="5" rx="8" ry="3" />
          <path d="M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5" />
          <path d="M4 11v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6" />
        </svg>
        添加内置数据集
        <span
          className="inline-flex min-w-[20px] items-center justify-center rounded-full px-1.5 py-0.5 text-[10px] leading-none"
          style={{ background: "rgba(255,255,255,0.22)" }}
        >
          {loading ? "…" : items.length}
        </span>
      </button>

      {open && (
        <div
          className="absolute left-0 top-[calc(100%+8px)] z-[70] overflow-hidden rounded-xl animate-fade-in-fast"
          style={{
            width: "min(560px, calc(100vw - 32px))",
            background: "var(--clr-bg-card)",
            border: "1px solid var(--clr-border)",
            boxShadow: "var(--shadow-lg, 0 14px 36px rgba(0,0,0,0.16))",
          }}
        >
          <div className="px-4 py-3" style={{ borderBottom: "1px solid var(--clr-border)" }}>
            <p className="text-sm font-semibold" style={{ color: "var(--clr-text)" }}>
              内置单细胞数据集目录（{items.length} 个可直接添加）
            </p>
            <p className="mt-0.5 text-[11px]" style={{ color: "var(--clr-text-faint)" }}>
              添加后自动载入当前项目，无需下载和上传
            </p>
          </div>

          {error && (
            <p role="alert" className="px-4 py-2 text-xs" style={{ color: "var(--clr-danger)", background: "rgba(184,84,80,0.06)" }}>
              {error}
            </p>
          )}

          <div className="max-h-[min(560px,65vh)] overflow-y-auto p-2">
            {loading && (
              <p className="px-3 py-4 text-xs" style={{ color: "var(--clr-text-muted)" }}>正在加载数据集…</p>
            )}
            {!loading && items.length === 0 && (
              <p className="px-3 py-4 text-xs" style={{ color: "var(--clr-text-faint)" }}>暂无可添加的数据集</p>
            )}
            {items.map((dataset) => {
              const added = existingDatasetIds.includes(dataset.id);
              const adding = addingId === dataset.id;
              return (
                <div
                  key={dataset.id}
                  className="flex items-center justify-between gap-4 rounded-lg px-3 py-2.5 transition-colors hover:bg-[var(--clr-surface-hover)]"
                >
                  <div className="min-w-0">
                    <p className="truncate text-xs font-semibold" style={{ color: "var(--clr-text)" }} title={dataset.name}>
                      {dataset.name}
                    </p>
                    <p className="mt-0.5 text-[11px]" style={{ color: "var(--clr-text-faint)" }}>
                      {(dataset.cells_num ?? 0).toLocaleString()} 细胞
                      {dataset.tissue ? ` · ${dataset.tissue}` : ""}
                      {dataset.disease ? ` · ${dataset.disease}` : ""}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => handleAdd(dataset)}
                    disabled={added || adding || addingId !== null}
                    className="shrink-0 rounded-md px-3 py-1.5 text-[11px] font-semibold text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-50"
                    style={{ background: added ? "var(--clr-text-faint)" : "linear-gradient(135deg, var(--clr-amber-dark), var(--clr-amber))" }}
                  >
                    {added ? "已添加" : adding ? "添加中…" : "+ 添加"}
                  </button>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
