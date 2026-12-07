#!/usr/bin/env Rscript
# Default mini preview database generator for isolated UI Preview sandboxes.
#
# Runs inside the r-engine container with `--network=none` and writable access
# ONLY to the temporary sandbox `r-engine/data` directory (`PREVIEW_DATA_DIR`).
#
# To provide a synthetic mini fixture for a new database-backed analysis module,
# add `tests/r/seed_preview_dbs.R` in your PR (it overrides this default script
# inside UI Preview while keeping the same env contract):
#   - PREVIEW_DATA_DIR:     writable path mapped to sandbox `r-engine/data`
#   - PREVIEW_MANIFEST_OUT: JSON path recording seeded mini fixtures

data_dir <- Sys.getenv("PREVIEW_DATA_DIR", unset = "/preview-data")
manifest_out <- Sys.getenv("PREVIEW_MANIFEST_OUT", unset = file.path(data_dir, ".preview-dbs.json"))

seeded <- list()

# 1. SCENIC hg38 mini cisTarget gene-ranking fixture (~2 KB real Arrow Feather)
#    Allows Phase 2 SCENIC parameter panel to discover and select a valid hg38 DB
#    without downloading GB-scale real cisTarget archives.
cistarget_dir <- file.path(data_dir, "cistarget")
dir.create(cistarget_dir, recursive = TRUE, showWarnings = FALSE)

existing_scenic <- list.files(
  cistarget_dir,
  pattern = "genes_vs_motifs[.]rankings[.]feather$",
  full.names = TRUE
)
if (length(existing_scenic) == 0L) {
  if (!requireNamespace("arrow", quietly = TRUE)) {
    stop("Required package 'arrow' could not be loaded inside preview DB seeder.")
  }
  arrow::set_cpu_count(2L)
  arrow::set_io_thread_count(2L)
  fixture_name <- "hg38__refseq-r80__10kb_up_and_down_tss.mc9nr.genes_vs_motifs.rankings.feather"
  fixture_path <- file.path(cistarget_dir, fixture_name)
  mini_df <- data.frame(
    motifs = c("cisbp__M0001", "cisbp__M0002", "cisbp__M0003"),
    CD3D = c(1L, 2L, 3L),
    MS4A1 = c(2L, 1L, 3L),
    NKG7 = c(3L, 2L, 1L),
    LYZ = c(1L, 3L, 2L),
    stringsAsFactors = FALSE
  )
  arrow::write_ipc_file(mini_df, fixture_path)
  seeded[[length(seeded) + 1L]] <- list(
    module = "scenic",
    genome = "hg38",
    path = file.path("cistarget", fixture_name),
    bytes = as.integer(file.info(fixture_path)$size),
    note = "synthetic mini Arrow Feather fixture for UI parameter preview (not full cisTarget computation)"
  )
}

if (requireNamespace("jsonlite", quietly = TRUE)) {
  payload <- list(databases = seeded)
  jsonlite::write_json(payload, manifest_out, auto_unbox = TRUE, pretty = TRUE)
}

message("[ui-preview:dbs] Seeded ", length(seeded), " mini preview database fixture(s).")
