// 服务端以 MiB 为单位；对小文件切换单位，避免四舍五入成 0 MB。
export function formatUploadSize(mb?: number): string {
  if (mb == null || !Number.isFinite(mb) || mb <= 0) return "—";
  if (mb < 1 / 1024) return `${Math.max(1, Math.round(mb * 1024 ** 2))} B`;
  if (mb < 1) return `${Number((mb * 1024).toFixed(2))} KB`;
  return `${Number(mb.toFixed(2))} MB`;
}

export interface UploadedFile {
  dataset_id?: string;
  name: string;
  path: string;
  metadata_columns?: string[];
  n_cells?: number;
  n_genes?: number;
  n_rows?: number;
  n_cols?: number;
  file_size_mb?: number;
  samples?: { name: string; cell_count: number }[];
  ensembl_version?: string;
}

// 用同一份计划驱动页面样本名、分组键与 QC 的单样本文件命名。
export function buildUploadSamplePlan(files: UploadedFile[]) {
  const used = new Set(files.flatMap(f =>
    f.samples && f.samples.length > 1 ? f.samples.map(s => s.name) : []));
  const singleSampleNames: Record<string, string> = {};
  const sampleRows = files.flatMap(f => {
    let samples: { name: string; cell_count?: number }[] = f.samples ?? [];
    if (samples.length <= 1) {
      const stem = f.name.replace(/\.(rds|h5ad|h5seurat|rdata|loom|h5)$/i, "");
      const base = files.length === 1 ? (samples[0]?.name || stem) : stem;
      let name = base;
      let suffix = 2;
      while (used.has(name)) name = `${base} (${suffix++})`;
      used.add(name);
      singleSampleNames[f.path] = name;
      samples = [{ name, cell_count: samples[0]?.cell_count ?? f.n_cells ?? f.n_rows }];
    }
    return samples.map(s => ({
      fileName: f.name,
      filePath: f.path,
      sampleName: s.name,
      cellCount: s.cell_count,
      geneCount: f.n_genes ?? f.n_cols,
      fileSizeMb: f.file_size_mb,
      ensemblVersion: f.ensembl_version ?? "unknown",
    }));
  });
  return { sampleRows, singleSampleNames };
}

type SampleIdentity = { filePath: string; sampleName: string };

// 添加或移除文件导致单样本名称变化时，按文件归属迁移已选择的分组。
export function remapUploadSampleGroups(previous: SampleIdentity[], next: SampleIdentity[],
                                        groups: Record<string, string>) {
  const result: Record<string, string> = {};
  for (const row of next) {
    const oldRows = previous.filter(old => old.filePath === row.filePath);
    const old = oldRows.find(old => old.sampleName === row.sampleName) ??
      (oldRows.length === 1 && next.filter(n => n.filePath === row.filePath).length === 1 ? oldRows[0] : undefined);
    if (old && groups[old.sampleName] !== undefined) result[row.sampleName] = groups[old.sampleName];
  }
  return result;
}
