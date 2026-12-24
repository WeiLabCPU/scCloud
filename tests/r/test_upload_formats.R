# Run in the R engine image, using the same file readers as /inspect and QC.
suppressPackageStartupMessages(library(Seurat))
for (expr in as.list(parse("r-engine/plumber.R"))) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]])[1] %in% c("read_anndata_input", "read_upload_object",
                                      "upload_sample_name")) eval(expr)
}
out <- tempfile("upload-formats-")
dir.create(out)
path <- function(ext) file.path(out, paste0("test.", ext))
genes <- c("ACTB", "GAPDH", "CD74")
cells <- paste0("cell", 1:4)
x <- matrix(as.integer(1:12), nrow = 3, dimnames = list(genes, cells))
options(Seurat.object.assay.version = "v3")
obj <- CreateSeuratObject(counts = x)
obj$Sample <- c("S1", "S1", "S2", "S2")
saveRDS(obj, path("rds"))
save(obj, file = path("rdata"))
SeuratDisk::SaveH5Seurat(obj, filename = path("h5Seurat"), verbose = FALSE)
writeLines('
import sys
from pathlib import Path
import anndata, h5py, loompy, numpy as np, pandas as pd, scipy.sparse as sp
root = Path(sys.argv[1])
x = sp.csc_matrix(np.arange(1, 13, dtype=np.int32).reshape(4, 3).T)
genes = np.array(["ACTB", "GAPDH", "CD74"])
cells = np.array(["cell1", "cell2", "cell3", "cell4"])
obs = pd.DataFrame({"Sample": ["S1", "S1", "S2", "S2"]}, index=cells)
anndata.AnnData(X=x.T, obs=obs, var=pd.DataFrame(index=genes)).write_h5ad(root / "test.h5ad")
loompy.create(str(root / "test.loom"), x.toarray(), {"Gene": genes}, {"CellID": cells})
with h5py.File(root / "test.h5", "w") as f:
    mat = f.create_group("matrix")
    for k in ["data", "indices", "indptr", "shape"]:
        mat[k] = getattr(x, k)
    mat["barcodes"] = cells.astype("S")
    ft = mat.create_group("features")
    ft["id"] = ft["name"] = genes.astype("S")
    ft["feature_type"] = np.array(["Gene Expression"] * 3, dtype="S")
    ft["genome"] = np.array(["GRCh38"] * 3, dtype="S")
', path("py"))
stopifnot(system2("python3", shQuote(c(path("py"), out)),
                  env = "PYTHONPATH=/opt/upload-python") == 0)
info <- read_anndata_input(path("h5ad"), "h5ad", out, inspect = TRUE)
stopifnot(info$n_cells == 4, info$n_genes == 3, length(info$samples) == 2,
          all(vapply(info$samples, function(s) s$cell_count == 2, logical(1))))
for (ext in c("rds", "rdata", "h5Seurat", "h5ad", "loom", "h5")) {
  value <- read_upload_object(path(ext), tolower(ext))
  actual <- as.matrix(SeuratObject::LayerData(value, layer = "counts"))
  stopifnot(identical(dimnames(actual), dimnames(x)), all(actual == x))
  if (ext %in% c("rds", "rdata", "h5Seurat", "h5ad"))
    stopifnot(identical(as.character(value$Sample), as.character(obj$Sample)))
}
stopifnot(upload_sample_name("1234abcd_test.loom") == "test")
saveRDS(list(), path("bad.rds"))
stopifnot(inherits(try(read_upload_object(path("bad.rds"), "rds"), silent = TRUE), "try-error"))
cat("All six upload readers preserve counts and matrix orientation\n")
