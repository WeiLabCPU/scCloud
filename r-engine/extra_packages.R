#!/usr/bin/env Rscript
# Incremental R package manifest for layered r-engine/Dockerfile builds.
#
# To add a new CRAN, Bioconductor, or GitHub R package without rebuilding the
# 600+ base library from scratch, declare it below and open a PR.
# GitHub Actions (r-engine-ci.yml / docker-publish.yml) will build a new layer
# on top of the digest-pinned base image and verify every package loads cleanly.
#
# Examples:
#   CRAN_PACKAGES <- c("patchwork", "ggrepel")
#   BIOC_PACKAGES <- c("ComplexHeatmap")
#   GITHUB_PACKAGES <- c(SomePkg = "owner/repo@<commit_sha>")

CRAN_PACKAGES <- c("hdf5r")
BIOC_PACKAGES <- character()
GITHUB_PACKAGES <- character()

# Core packages that must remain loadable in every published r-engine image.
REQUIRED_BASE_PACKAGES <- c(
  "Seurat",
  "SeuratDisk",
  "plumber",
  "redux",
  "Matrix",
  "jsonlite",
  "SCENIC",
  "RcisTarget",
  "GENIE3",
  "AUCell",
  "arrow",
  "BiocParallel",
  "org.Hs.eg.db",
  "org.Mm.eg.db",
  "pheatmap"
)

cran_mirror <- Sys.getenv("CRAN_MIRROR", unset = "https://cloud.r-project.org")
if (!nzchar(cran_mirror)) {
  cran_mirror <- "https://cloud.r-project.org"
}
options(repos = c(CRAN = cran_mirror))

extract_github_pkg_name <- function(spec, explicit_name = "") {
  if (nzchar(explicit_name)) {
    return(explicit_name)
  }
  no_ref <- sub("[@#].*$", "", spec)
  sub("^.*/", "", no_ref)
}

site_lib <- "/usr/local/lib/R/site-library"
existing_dirs <- if (dir.exists(site_lib)) list.files(site_lib, full.names = TRUE) else character()

# 探测和验证均在新进程中运行。安装进程不能持有即将替换的包的 lazy-load 缓存。
packages_loadable <- function(packages) {
  if (!length(packages)) return(logical())
  request <- tempfile(fileext = ".rds")
  result <- tempfile(fileext = ".rds")
  on.exit(unlink(c(request, result)), add = TRUE)
  saveRDS(list(packages = packages, libraries = .libPaths()), request)
  code <- paste(
    "args <- commandArgs(TRUE); request <- readRDS(args[1]);",
    ".libPaths(request$libraries);",
    "loaded <- vapply(request$packages, requireNamespace, logical(1), quietly = TRUE);",
    "saveRDS(loaded, args[2])"
  )
  status <- system2(file.path(R.home("bin"), "Rscript"),
                    c("--vanilla", "-e", shQuote(code), shQuote(request), shQuote(result)))
  if (status != 0L || !file.exists(result)) stop("R package load check failed in subprocess")
  readRDS(result)
}

missing_cran <- CRAN_PACKAGES[!packages_loadable(CRAN_PACKAGES)]
if (length(missing_cran) > 0L) {
  message("[r-engine] Installing incremental CRAN packages: ", paste(missing_cran, collapse = ", "))
  install.packages(missing_cran, Ncpus = max(1L, min(4L, parallel::detectCores(logical = TRUE))))
}

missing_bioc <- BIOC_PACKAGES[!packages_loadable(BIOC_PACKAGES)]
if (length(missing_bioc) > 0L) {
  message("[r-engine] Installing incremental Bioconductor packages: ", paste(missing_bioc, collapse = ", "))
  BiocManager::install(missing_bioc, ask = FALSE, update = FALSE)
}

github_pkg_names <- character()
if (length(GITHUB_PACKAGES) > 0L) {
  gh_names <- names(GITHUB_PACKAGES)
  if (is.null(gh_names)) {
    gh_names <- rep("", length(GITHUB_PACKAGES))
  }
  for (i in seq_along(GITHUB_PACKAGES)) {
    spec <- unname(GITHUB_PACKAGES[[i]])
    pkg <- extract_github_pkg_name(spec, gh_names[[i]])
    github_pkg_names <- c(github_pkg_names, pkg)
    if (!packages_loadable(pkg)) {
      message("[r-engine] Installing incremental GitHub package ", pkg, " from ", spec)
      remotes::install_github(spec, upgrade = "never", build_vignettes = FALSE)
    }
  }
}

# Only relax permissions on newly installed package directories to avoid
# OverlayFS copy-up of the 600+ prebuilt base packages in site-library.
if (dir.exists(site_lib)) {
  new_dirs <- setdiff(list.files(site_lib, full.names = TRUE), existing_dirs)
  if (length(new_dirs) > 0L) {
    status <- system2("chmod", c("-R", "a+rX", new_dirs))
    if (!identical(status, 0L)) {
      stop("Failed to set a+rX permissions on newly installed R packages")
    }
  }
}

all_required <- unique(c(REQUIRED_BASE_PACKAGES, CRAN_PACKAGES, BIOC_PACKAGES, github_pkg_names))
loaded_ok <- packages_loadable(all_required)
if (!all(loaded_ok)) {
  stop(
    "Missing or unloadable R packages after incremental install: ",
    paste(all_required[!loaded_ok], collapse = ", ")
  )
}

message("[r-engine] Verified ", length(all_required), " required R packages.")
