source("r-engine/R/utils.R")

umap_calls <- list()
RunUMAP <- function(object, reduction = "pca", dims, ...) {
  dots <- list(...)
  umap_calls[[length(umap_calls) + 1]] <<- list(
    reduction = reduction,
    dims = dims,
    metric = dots$metric
  )
  if (length(umap_calls) == 1) {
    stop("Non-finite entries in the input matrix")
  }
  list(object = object, metric = dots$metric)
}

result <- RunUMAPWithFallback("seurat-object", dims = 1:30, verbose = FALSE)
stopifnot(
  length(umap_calls) == 2L,
  identical(umap_calls[[1]]$reduction, "pca"),
  identical(umap_calls[[1]]$dims, 1:30),
  is.null(umap_calls[[1]]$metric),
  identical(umap_calls[[2]]$metric, "euclidean"),
  identical(result$metric, "euclidean")
)

umap_calls <- list()
RunUMAP <- function(object, reduction = "pca", dims, ...) {
  umap_calls[[length(umap_calls) + 1]] <<- TRUE
  stop("some unrelated UMAP failure")
}
stopifnot(inherits(
  try(RunUMAPWithFallback("seurat-object", dims = 1:30), silent = TRUE),
  "try-error"
))
stopifnot(length(umap_calls) == 1L)

for (source_file in c("r-engine/plumber.R", "r-engine/R/data_plot.R")) {
  source_text <- paste(readLines(source_file, warn = FALSE), collapse = "\n")
  stopifnot(grepl("RunUMAPWithFallback(", source_text, fixed = TRUE))
}

cat("UMAP fallback and integration checks passed\n")
