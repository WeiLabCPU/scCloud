# A parent process must not retain package namespaces while installing replacements.
for (e in as.list(parse('r-engine/extra_packages.R'))) {
  if (is.call(e) && identical(e[[1]], as.name('<-')) &&
      identical(e[[2]], as.name('packages_loadable'))) eval(e)
}
stopifnot(exists('packages_loadable'))
out <- tempfile('package-load-')
dir.create(out)
lib <- file.path(out, 'lib')
dir.create(lib)
.libPaths(c(lib, .libPaths()))
pkg <- file.path(out, 'CacheProbe')
dir.create(file.path(pkg, 'R'), recursive = TRUE)
writeLines('export(value)', file.path(pkg, 'NAMESPACE'))
install_probe <- function(version, broken = FALSE) {
  writeLines(c('Package: CacheProbe', paste0('Version: ', version),
               'Title: Package Load Regression Fixture', 'Description: Local test fixture.',
               'Author: Test', 'Maintainer: Test <test@example.com>', 'License: MIT'),
             file.path(pkg, 'DESCRIPTION'))
  writeLines(c('value <- function() 1', if (broken) '.onLoad <- function(...) stop("fixture load failure")'),
             file.path(pkg, 'R', 'value.R'))
  status <- system2(file.path(R.home('bin'), 'R'),
                    c('CMD', 'INSTALL', '--no-test-load', '-l', shQuote(lib), shQuote(pkg)))
  stopifnot(status == 0L)
}
install_probe('0.0.1')
stopifnot(isTRUE(packages_loadable('CacheProbe')), !'CacheProbe' %in% loadedNamespaces())
# Even a cached success in the caller cannot hide an unloadable replacement on disk.
stopifnot(requireNamespace('CacheProbe', quietly = TRUE))
install_probe('0.0.2', broken = TRUE)
stopifnot(requireNamespace('CacheProbe', quietly = TRUE), !packages_loadable('CacheProbe'))
install_probe('0.0.3')
stopifnot(isTRUE(packages_loadable('CacheProbe')), !packages_loadable('MissingFixturePackage'),
          length(packages_loadable(character())) == 0L)
unlink(out, recursive = TRUE)
cat('Fresh-process package checks observe replacements and load failures\n')
