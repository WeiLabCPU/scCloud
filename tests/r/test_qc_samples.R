# Execute the real QC route through merge, sample inference and group assignment.
suppressPackageStartupMessages(library(Seurat))
expressions <- as.list(parse('r-engine/plumber.R'))
for (e in expressions) {
  if (is.call(e) && identical(e[[1]], as.name('<-')) &&
      as.character(e[[2]])[1] %in% c('read_upload_object', 'read_anndata_input',
                                    'upload_sample_name', 'prepare_qc_samples')) eval(e)
}
route <- eval(Filter(function(e) is.call(e) && identical(e[[1]], as.name('function')) &&
                      any(grepl('multi_file_merged <- FALSE', deparse(e), fixed = TRUE)), expressions)[[1]])
`%||%` <- function(x, y) if (is.null(x)) y else x
detect_gene_id_type <- function(...) list(id_type = 'symbol')
# Stop before unrelated QC plots, after the production sample/group logic has run.
create_progress_reporter <- function(...) function(percent, ...) {
  if (percent == 20) {
    obj <- get('exp', parent.frame())
    stop(structure(list(message = 'Captured QC input', object = obj),
                   class = c('qc_input', 'error', 'condition')))
  }
}
out <- tempfile('qc-samples-')
dir.create(out)
counts <- matrix(as.integer(1:12), 3, 4,
                 dimnames = list(c('ACTB', 'CD3D', 'MS4A1'), paste0('cell', 1:4)))
write_sample <- function(name, samples) {
  obj <- CreateSeuratObject(counts = counts)
  if (!is.null(samples)) obj$Sample <- samples
  path <- file.path(out, name)
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  saveRDS(obj, path)
  path
}
qc <- function(paths, groups = list(), names = NULL) {
  req <- list(postBody = jsonlite::toJSON(list(project_path = out,
    params = list(rds_file_paths = if (length(paths) > 1) paths else NULL,
                  rds_file_path = paths[[1]], single_sample_names = names,
                  sample_groups = groups)), auto_unbox = TRUE, null = 'null'))
  obj <- tryCatch(route(req), qc_input = function(e) e$object)
  total <- sum(vapply(Layers(obj[['RNA']], search = '^counts'),
                       function(layer) sum(LayerData(obj, assay = 'RNA', layer = layer)), numeric(1)))
  stopifnot(inherits(obj, 'Seurat'), ncol(obj) == 4 * length(paths),
            total == sum(counts) * length(paths))
  obj
}
a <- write_sample('12345678_donorA.rds', 'sample1')
b <- write_sample('abcdef12_donorB.rds', 'sample1')
x <- qc(c(a, b), list(donorA = 'Control', donorB = 'Case'))
stopifnot(identical(sort(unique(x$Sample)), c('donorA', 'donorB')),
          all(table(x$Sample) == 4), all(x$Group[x$Sample == 'donorA'] == 'Control'),
          all(x$Group[x$Sample == 'donorB'] == 'Case'))
# Real multi-sample files retain internal groups.
a <- write_sample('multiA.rds', c('S1', 'S1', 'S2', 'S2'))
b <- write_sample('multiB.rds', c('S3', 'S3', 'S4', 'S4'))
x <- qc(c(a, b), list(S1 = 'Control', S2 = 'Case', S3 = 'Control', S4 = 'Case'))
stopifnot(identical(sort(unique(x$Sample)), paste0('S', 1:4)), all(table(x$Sample) == 2),
          all(x$Group[x$Sample %in% c('S1', 'S3')] == 'Control'))
# Reserve multi-sample names, including a collision with a single-sample filename.
b <- write_sample('S1.rds', 'sample1')
x <- qc(c(b, a))
stopifnot(identical(sort(unique(x$Sample)), c('S1', 'S1 (2)', 'S2')))
# UUID stripping and duplicate basenames must not merge or overwrite files.
a <- write_sample('one/12345678_donor.rds', 'sample1')
b <- write_sample('two/abcdef12_donor.rds', 'sample1')
x <- qc(c(a, b))
stopifnot(identical(sort(unique(x$Sample)), c('donor', 'donor (2)')), all(table(x$Sample) == 4))
# Explicit UI names are also the keys used for group assignment.
names <- setNames(list('Uploaded A', 'Uploaded B'), c(a, b))
x <- qc(c(a, b), list('Uploaded A' = 'Control', 'Uploaded B' = 'Case'), names)
stopifnot(all(x$Group[x$Sample == 'Uploaded A'] == 'Control'),
          all(x$Group[x$Sample == 'Uploaded B'] == 'Case'))
stopifnot(all(qc(a)$Sample == 'sample1'))
x <- qc(write_sample('no-metadata.rds', NULL))
stopifnot(all(x$Sample == 'no-metadata'))
unlink(out, recursive = TRUE)
cat('QC file identity, multi-sample preservation and UI group mapping passed\n')
