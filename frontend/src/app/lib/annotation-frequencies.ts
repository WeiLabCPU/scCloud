export interface FreqTableRow {
  CellType: string;
  Sample: string;
  Freq: number;
}

// 与 RunAnno 的 prop.table(..., margin = 2) 一致。旧占比已丢失簇信息，只用于保留排列顺序。
export function annotationFrequencies(
  celltypes: string[] | undefined,
  samples: string[] | undefined,
  previous: FreqTableRow[] = [],
  expectedCells?: number,
): FreqTableRow[] | undefined {
  if (!celltypes?.length || samples?.length !== celltypes.length ||
      (expectedCells != null && expectedCells !== celltypes.length)) return undefined;

  const totals = new Map<string, number>();
  const counts = new Map<string, Map<string, number>>();
  for (let i = 0; i < celltypes.length; i++) {
    const type = celltypes[i];
    const sample = samples[i];
    if (!type || !sample) return undefined;
    totals.set(sample, (totals.get(sample) ?? 0) + 1);
    let bySample = counts.get(type);
    if (!bySample) {
      bySample = new Map();
      counts.set(type, bySample);
    }
    bySample.set(sample, (bySample.get(sample) ?? 0) + 1);
  }

  const sampleOrder = new Set([...previous.map(r => r.Sample), ...totals.keys()]);
  const typeOrder = new Set([...previous.map(r => r.CellType), ...counts.keys()]);
  const rows: FreqTableRow[] = [];
  for (const sample of sampleOrder) {
    const total = totals.get(sample);
    if (!total) continue;
    for (const type of typeOrder) {
      const bySample = counts.get(type);
      if (bySample) {
        rows.push({ CellType: type, Sample: sample, Freq: (bySample.get(sample) ?? 0) / total });
      }
    }
  }
  return rows;
}
