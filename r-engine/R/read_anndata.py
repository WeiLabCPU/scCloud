"""Isolate Python/HDF5 from R. Only materialize expression data during import."""

import json
import sys
from pathlib import Path

import anndata as ad
import scipy.io
import scipy.sparse as sp


def read_data(path, fmt, dest, inspect):
    if fmt == "loom":
        data = ad.read_loom(path, sparse=True)
    elif fmt == "h5ad":
        data = ad.read_h5ad(path, backed="r" if inspect else None)
    else:
        raise ValueError("Unsupported AnnData input")

    try:
        matrix = data if data.X is not None else data.raw
        if matrix is None or not data.n_obs or not matrix.n_vars:
            raise ValueError("Empty expression matrix")
        genes = matrix.var_names.astype(str)
        if inspect:
            gene_ids = next((matrix.var[k].astype("string").fillna("N/A").tolist()
                             for k in ("gene_ids", "ensembl_id") if k in matrix.var), None)
            samples = []
            if "Sample" in data.obs:
                counts = data.obs["Sample"].dropna().astype(str).value_counts()
                samples = [dict(name=name, cell_count=int(n)) for name, n in counts.items()]
            info = dict(n_cells=data.n_obs, n_genes=matrix.n_vars, genes=genes.tolist(),
                        gene_ids=gene_ids, metadata_columns=list(data.obs), samples=samples)
            (dest / "info.json").write_text(json.dumps(info), encoding="utf-8")
        else:
            data.obs_names_make_unique()
            scipy.io.mmwrite(dest / "matrix.mtx", sp.csc_matrix(matrix.X.T))
            (dest / "genes.json").write_text(json.dumps(genes.tolist()), encoding="utf-8")
            data.obs.to_csv(dest / "obs.csv", index_label="barcode")
    finally:
        if data.isbacked:
            data.file.close()


if __name__ == "__main__":
    read_data(sys.argv[1], sys.argv[2], Path(sys.argv[3]), sys.argv[4] == "inspect")
