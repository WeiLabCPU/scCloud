source("r-engine/R/utils.R")

boundary_cells <- c(4, 7, 10)
for (n_cells in boundary_cells) {
  perplexity <- compute_tsne_perplexity(n_cells)
  limit <- (n_cells - 1) / 3
  stopifnot(
    is.finite(perplexity),
    perplexity > 0,
    perplexity < limit
  )
}

stopifnot(identical(compute_tsne_perplexity(3000), 30))

for (source_file in c("r-engine/plumber.R", "r-engine/R/data_plot.R")) {
  source_text <- paste(readLines(source_file, warn = FALSE), collapse = "\n")
  stopifnot(grepl("compute_tsne_perplexity(ncol(pro))", source_text, fixed = TRUE))
}

cat("t-SNE perplexity boundary and integration checks passed\n")
