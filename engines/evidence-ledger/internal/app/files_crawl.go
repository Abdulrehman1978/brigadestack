package app

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/ingest"
	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/sources"
	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/toolpath"
)

// Files are committed individually before advancing the cursor. A killed run
// replays at most its current file. Content hashes also catch same-stat edits.
// Failed non-budget exports stay uncached and are retried on the next sweep.
const filesCrawlMaxBytes = 8 * 1024 * 1024

func cmdCrawlFiles(args []string, out, errw io.Writer) int {
	return crawlFiles(args, out, errw, filepath.WalkDir, os.Open)
}

// Filesystem operations are passed in so error paths can be tested as root.
func crawlFiles(args []string, out, errw io.Writer, walkDir func(string, fs.WalkDirFunc) error, openFile func(string) (*os.File, error)) int {
	asJSON, dryRun, args := splitWrapperFlags(args)
	// Keep the existing exporter dry-run contract without updating checkpoints.
	if dryRun {
		// Budget controls belong to the wrapper, including on a dry run.
		filtered := []string{}
		for i := 0; i < len(args); i++ {
			name := strings.TrimLeft(strings.SplitN(args[i], "=", 2)[0], "-")
			if strings.HasPrefix(args[i], "-") && (name == "budget" || name == "max-files") {
				if !strings.Contains(args[i], "=") && i+1 < len(args) {
					i++
				}
				continue
			}
			filtered = append(filtered, args[i])
		}
		args = filtered
		if asJSON {
			args = append(args, "--json")
		}
		return cmdCrawlSourceHarvest("files", "files", append(args, "--dry-run"), out, errw)
	}
	flags := flag.NewFlagSet("crawl files", flag.ContinueOnError)
	flags.SetOutput(errw)
	flags.Usage = func() {
		fmt.Fprintln(errw, "usage: brigade-evidence crawl files <path> [options]")
		flags.PrintDefaults()
	}
	source := flags.String("source", "files", "source kind")
	collection := flags.String("collection", "", "collection ID")
	kind := flags.String("collection-kind", "files", "collection kind")
	glob := flags.String("glob", "*.txt,*.md,*.markdown", "comma-separated filename globs")
	budget := flags.Duration("budget", 600*time.Second, "time budget, returns success with a resume cursor")
	maxFiles := flags.Int("max-files", 1000, "maximum files to export per run")
	output := flags.String("out", "-", "export stream destination (must be stdout)")
	limit := flags.Int("limit", 0, "maximum files to export per run (alias)")
	// Exporter flags historically accept a leading path.
	path := ""
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		path, args = args[0], args[1:]
	}
	if err := flags.Parse(args); err != nil {
		if err == flag.ErrHelp {
			return 0
		}
		return 1
	}
	if path == "" && flags.NArg() == 1 {
		path = flags.Arg(0)
	} else if flags.NArg() != 0 {
		return fatalf(errw, "crawl files: expected one path")
	}
	if *output != "-" {
		return fatalf(errw, "crawl files: --out must be - for archive ingestion")
	}
	if path == "" || *budget <= 0 || *budget > 600*time.Second || *maxFiles <= 0 {
		return fatalf(errw, "crawl files: path, positive max-files and budget up to 10m are required")
	}
	if *limit > 0 {
		*maxFiles = *limit
	}
	inputPath := path
	root, err := filepath.Abs(path)
	if err != nil {
		return fatalf(errw, "crawl files: %s", err)
	}
	info, err := os.Lstat(root)
	if err != nil {
		return fatalf(errw, "crawl files: %s", err)
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return fatalf(errw, "crawl files: symlink root refused")
	}
	if *collection == "" {
		*collection = defaultCollection("files", path)
	}
	for _, pattern := range strings.Split(*glob, ",") {
		if _, err := filepath.Match(strings.TrimSpace(pattern), ""); err != nil {
			return fatalf(errw, "crawl files: %s", err)
		}
	}
	if err := toolpath.Require("sourceharvest", toolpath.HintSourceHarvest); err != nil {
		return fatalf(errw, "crawl files: %s", err)
	}
	db, paths, err := openMigrated()
	if err != nil {
		return fatalf(errw, "crawl files: %s", err)
	}
	defer db.Close()
	if err := prepareFilesCrawlDB(db); err != nil {
		return fatalf(errw, "crawl files: %s", err)
	}
	identity := sha256.Sum256([]byte(strings.Join([]string{root, filepath.Clean(inputPath), *source, *collection, *kind, *glob}, "\x00")))
	profile := hex.EncodeToString(identity[:])
	// The cursor belongs to one walk profile, but the cache records what the archive
	// holds for a file. Archive items are keyed by source, collection and path, not by
	// glob or root, so profiles that overlap on a file must share its cache entry.
	cacheIdentity := sha256.Sum256([]byte(strings.Join([]string{*source, *collection, *kind}, "\x00")))
	cacheProfile := hex.EncodeToString(cacheIdentity[:])
	cursor := ""
	err = db.QueryRow(`select path from files_crawl_cursor where profile=?`, profile).Scan(&cursor)
	if err != nil && err != sql.ErrNoRows {
		return fatalf(errw, "crawl files: %s", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), *budget)
	defer cancel()
	warnings := []string{}
	busyWarning := false
	warnBusy := func() {
		if !busyWarning {
			warnings = append(warnings, "bounded stop: stopped on a busy archive, "+ingest.DiagnoseLockHolder(paths.DBPath))
			busyWarning = true
		}
	}
	retryBusy := func(fn func() error) error {
		deadline, _ := ctx.Deadline()
		retriedBusy := false
		err := ingest.RetryOnBusy(fn, ingest.BusyRetryOptions{
			OnRetry:      func(int, int, time.Duration, error) { retriedBusy = true },
			Attempts:     math.MaxInt,
			MaxTotalWait: max(time.Nanosecond, time.Until(deadline)),
			Sleep: func(wait time.Duration) {
				timer := time.NewTimer(wait)
				defer timer.Stop()
				select {
				case <-ctx.Done():
				case <-timer.C:
				}
			},
		})
		// A retry can hit the budget or exporter cap before another write.
		if ingest.IsBusy(err) || (retriedBusy && err == fs.SkipAll) {
			warnBusy()
		}
		return err
	}
	exported, skipped, inserted := 0, 0, 0
	parsedFiles := map[string]bool{}
	type pendingFile struct {
		path, exportPath, digest string
		stat                     fs.FileInfo
	}
	batch := []pendingFile{}
	singlePath := ""
	collecting := true
	pending := false
	entries := 0
	checkpoint := func(path string) error {
		if err := retryBusy(func() error {
			_, err := db.Exec(`insert into files_crawl_cursor values(?,?) on conflict(profile) do update set path=excluded.path`, profile, path)
			return err
		}); err != nil {
			return err
		}
		cursor = path
		return nil
	}
	// WalkDir orders siblings, not full paths. NUL-separated components preserve
	// that order, including a directory named a next to a file named a.txt.
	order := func(path string) string { return strings.ReplaceAll(path, string(filepath.Separator), "\x00") }
	warnAndInvalidate := func(path string, err error) error {
		warnings = append(warnings, fmt.Sprintf("%s: %s", path, err))
		return retryBusy(func() error {
			_, err := db.Exec(`delete from files_crawl_cache where profile=? and path=?`, cacheProfile, path)
			return err
		})
	}
	warnAndCheckpoint := func(path string, err error) error {
		if collecting && len(batch) > 0 {
			pending = true
			return fs.SkipAll
		}
		if err := warnAndInvalidate(path, err); err != nil {
			return err
		}
		if order(path) > order(cursor) {
			return checkpoint(path)
		}
		return nil
	}
	startCursor := cursor
	err = walkDir(root, func(path string, d fs.DirEntry, walkErr error) error {
		if ctx.Err() != nil || entries >= 10000 {
			pending = true
			return fs.SkipAll
		}
		if walkErr != nil {
			if err := warnAndCheckpoint(path, walkErr); err != nil {
				return err
			}
			if d != nil && d.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		if path != root && startCursor != "" && order(path) <= order(startCursor) {
			if d.IsDir() && path != startCursor && !strings.HasPrefix(startCursor, path+string(filepath.Separator)) {
				return fs.SkipDir
			}
			if !d.IsDir() {
				return nil
			}
		}
		entries++
		name := strings.ToLower(d.Name())
		if d.IsDir() {
			if len(batch) == 0 && order(path) > order(cursor) {
				cursor = path
			}
			if path != root && (strings.HasPrefix(name, ".") || name == "node_modules" || name == "backup" || name == "backups" || name == "deleted") {
				return fs.SkipDir
			}
			return nil
		}
		// Once a cold file is queued, only its completion marker can
		// advance the cursor. Ignored entries may follow it in this walk.
		cursorBeforeFile := cursor
		if len(batch) == 0 {
			cursor = path
		}
		if !d.Type().IsRegular() || strings.HasPrefix(name, ".") || strings.Contains(name, ".bak") || strings.Contains(name, "backup") {
			return nil
		}
		match := false
		for _, pattern := range strings.Split(*glob, ",") {
			ok, _ := filepath.Match(strings.TrimSpace(pattern), d.Name())
			match = match || ok
		}
		if !match {
			return nil
		}
		cursor = cursorBeforeFile
		stat, err := d.Info()
		if err != nil {
			return warnAndCheckpoint(path, err)
		}
		if stat.Size() > filesCrawlMaxBytes {
			if len(batch) > 0 {
				pending = true
				return fs.SkipAll
			}
			warnings = append(warnings, fmt.Sprintf("%s: exceeds file size cap", path))
			return checkpoint(path)
		}
		f, err := openFile(path)
		if err != nil {
			return warnAndCheckpoint(path, err)
		}
		data, err := io.ReadAll(io.LimitReader(f, filesCrawlMaxBytes+1))
		_ = f.Close()
		if err != nil {
			return warnAndCheckpoint(path, err)
		}
		if len(data) > filesCrawlMaxBytes {
			if len(batch) > 0 {
				pending = true
				return fs.SkipAll
			}
			warnings = append(warnings, fmt.Sprintf("%s: exceeds file size cap", path))
			return checkpoint(path)
		}
		hash := sha256.Sum256(data)
		digest := hex.EncodeToString(hash[:])
		known := ""
		err = db.QueryRow(`select hash from files_crawl_cache where profile=? and path=?`, cacheProfile, path).Scan(&known)
		if err != nil && err != sql.ErrNoRows {
			return err
		}
		if known == digest {
			if len(batch) > 0 {
				pending = true
				return fs.SkipAll
			}
			skipped++
			return checkpoint(path)
		}
		if ctx.Err() != nil || exported >= *maxFiles {
			pending = true
			return fs.SkipAll
		}
		exportPath := path
		if !filepath.IsAbs(inputPath) {
			cwd, err := os.Getwd()
			if err != nil {
				return err
			}
			exportPath, err = filepath.Rel(cwd, path)
			if err != nil {
				return err
			}
			if !info.IsDir() {
				exportPath = inputPath
			}
		}
		// The external batch protocol is line-delimited. Pass paths with
		// line breaks as a single argv entry using the single-file interface.
		single := strings.ContainsAny(exportPath, "\r\n")
		if len(batch) > 0 && (single || singlePath != "") {
			pending = true
			return fs.SkipAll
		}
		if single {
			singlePath = exportPath
			if strings.HasPrefix(singlePath, "-") {
				singlePath = "." + string(filepath.Separator) + singlePath
			}
		}
		batch = append(batch, pendingFile{path: path, exportPath: exportPath, digest: digest, stat: stat})
		exported++
		return nil
	})
	collecting = false
	if err == fs.SkipAll {
		err = nil
	}
	if err == nil && len(batch) > 0 {
		err = retryBusy(func() error {
			attemptCtx, cancelAttempt := context.WithCancel(ctx)
			defer cancelAttempt()
			exportArgs := []string{"files", "--file-list", "-"}
			if singlePath != "" {
				exportArgs = []string{"files", singlePath}
			}
			exportArgs = append(exportArgs, "--source", *source, "--collection", *collection, "--collection-kind", *kind, "--glob", *glob, "--out", "-", "--json")
			cmd := exec.CommandContext(attemptCtx, "sourceharvest", exportArgs...)
			if singlePath == "" {
				var list strings.Builder
				for _, file := range batch {
					list.WriteString(file.exportPath)
					list.WriteByte('\n')
				}
				cmd.Stdin = strings.NewReader(list.String())
			}
			var stderr bytes.Buffer
			cmd.Stderr = &stderr
			stdout, wait, startErr := startFilesCrawlExporter(cmd, singlePath, &stderr)
			if startErr != nil {
				if ctx.Err() != nil {
					pending = true
					return fs.SkipAll
				}
				return toolpath.WrapExecErr("sourceharvest", toolpath.HintSourceHarvest, startErr)
			}
			completed := 0
			var incomplete []string
			recordScan := func(sourceKind, generatedHash string, scan sources.FileScan) error {
				if completed == len(batch) {
					return fmt.Errorf("sourceharvest emitted an extra file completion marker")
				}
				file := batch[completed]
				path := filepath.Clean(scan.Path)
				if path != file.path && path != filepath.Clean(file.exportPath) {
					return fmt.Errorf("sourceharvest emitted a file completion marker out of order")
				}
				scan.Path = file.path
				if scan.ContentHash == "" {
					scan.ContentHash = "sha256:" + file.digest
				}
				if scan.Size == 0 {
					scan.Size = file.stat.Size()
				}
				if scan.MTime == "" {
					scan.MTime = file.stat.ModTime().UTC().Format(time.RFC3339Nano)
				}
				// The importer commits records first. Scan, cache, and cursor
				// then commit together, so replay can only skip committed data.
				if err := retryBusy(func() error {
					tx, err := db.Begin()
					if err != nil {
						return err
					}
					defer tx.Rollback()
					if err := ingest.RecordSourceScansTx(tx, sourceKind, generatedHash, []sources.FileScan{scan}, true); err != nil {
						return err
					}
					if scan.Warnings > 0 {
						_, err = tx.Exec(`delete from files_crawl_cache where profile=? and path=?`, cacheProfile, file.path)
					} else {
						_, err = tx.Exec(`insert into files_crawl_cache values(?,?,?) on conflict(profile,path) do update set hash=excluded.hash`, cacheProfile, file.path, file.digest)
					}
					if err != nil {
						return err
					}
					if _, err := tx.Exec(`insert into files_crawl_cursor values(?,?) on conflict(profile) do update set path=excluded.path`, profile, file.path); err != nil {
						return err
					}
					return tx.Commit()
				}); err != nil {
					return err
				}
				cursor = file.path
				completed++
				if scan.Warnings > 0 {
					incomplete = append(incomplete, file.path)
					delete(parsedFiles, file.path)
				} else {
					parsedFiles[file.path] = true
				}
				return nil
			}
			result, importErr := ingest.ImportFilesReader(db, stdout, "sourceharvest://files "+root, *source, len(batch), recordScan, retryBusy)
			if importErr != nil {
				_ = stdout.Close()
				cancelAttempt()
			}
			waitErr := wait()
			inserted += result.Inserted
			if ctx.Err() == context.DeadlineExceeded {
				pending = true
				return fs.SkipAll
			}
			if errors.Is(importErr, ingest.ErrTruncatedFinalRecord) {
				if completed == len(batch) {
					warnings = append(warnings, importErr.Error())
				}
				if waitErr != nil && stderr.Len() > 0 {
					warnings = append(warnings, fmt.Sprintf("sourceharvest: %s: %v", strings.TrimSpace(stderr.String()), waitErr))
				}
				for _, file := range batch[completed:] {
					if invalidateErr := warnAndInvalidate(file.path, importErr); invalidateErr != nil {
						return invalidateErr
					}
				}
				return nil
			}
			if importErr != nil {
				return importErr
			}
			if waitErr != nil {
				warnings = append(warnings, fmt.Sprintf("sourceharvest: %s: %v", strings.TrimSpace(stderr.String()), waitErr))
				return nil
			}
			summary := parseSourceHarvestSummary(stderr.Bytes())
			warnings = append(warnings, summary.Warnings...)
			warnings = append(warnings, result.Warnings...)
			for _, path := range incomplete {
				warnings = append(warnings, fmt.Sprintf("%s: export incomplete, left uncached", path))
			}
			return nil
		})
	}
	if err == nil && len(batch) == 0 && !pending {
		err = retryBusy(func() error { return ingest.ResolvePendingFileRelations(db) })
	}
	if err == fs.SkipAll {
		pending = true
		err = nil
	}
	if ingest.IsBusy(err) {
		pending = true
		err = nil
	}
	if err != nil {
		return fatalf(errw, "crawl files: %s", err)
	}
	resumeCursor := cursor
	if !pending {
		cursor = ""
	}
	if err := checkpoint(cursor); err != nil {
		if !ingest.IsBusy(err) {
			return fatalf(errw, "crawl files: %s", err)
		}
		// A held writer can also prevent the final checkpoint. Keep the safe
		// in-memory cursor and let the persisted checkpoint replay older work.
		pending = true
		cursor = resumeCursor
	}
	result := map[string]any{"status": "complete", "inserted_items": inserted, "files_parsed": len(parsedFiles), "files_skipped": skipped, "warnings": warnings, "complete": !pending, "resume_cursor": cursor}
	if asJSON {
		writeJSON(out, result)
	} else {
		fmt.Fprintf(out, "imported=%d files_parsed=%d files_skipped=%d complete=%v resume_cursor=%q warnings=%d\n", inserted, len(parsedFiles), skipped, !pending, cursor, len(warnings))
	}
	return 0
}

// The single-file interface has no marker. Seal its output only after a
// successful process exit, then let the same importer validate and commit it.
func startFilesCrawlExporter(cmd *exec.Cmd, singlePath string, stderr *bytes.Buffer) (io.ReadCloser, func() error, error) {
	if singlePath == "" {
		stdout, err := cmd.StdoutPipe()
		if err != nil {
			return nil, nil, err
		}
		if err := cmd.Start(); err != nil {
			return nil, nil, err
		}
		return stdout, cmd.Wait, nil
	}
	reader, writer := io.Pipe()
	cmd.Stdout = writer
	if err := cmd.Start(); err != nil {
		_ = writer.Close()
		_ = reader.Close()
		return nil, nil, err
	}
	done := make(chan error, 1)
	go func() {
		err := cmd.Wait()
		if err == nil {
			summary := parseSourceHarvestSummary(stderr.Bytes())
			if _, err = io.WriteString(writer, "\n"); err == nil {
				err = ingest.WriteSourceScanSentinel(writer, sources.FileScan{
					Path: singlePath, Records: summary.Records, Warnings: len(summary.Warnings),
				})
			}
		}
		_ = writer.Close()
		done <- err
	}()
	return reader, func() error { return <-done }, nil
}

func prepareFilesCrawlDB(db *sql.DB) error {
	// The files importer keeps its next transaction open while completion callbacks
	// durably record scans, caches, and traversal checkpoints.
	db.SetMaxOpenConns(2)
	// Separate from source_scans: option changes and collections must not share
	// cache identities. Existing archive migrations need no rewrite.
	_, err := db.Exec(`create table if not exists files_crawl_cache (profile text not null, path text not null, hash text not null, primary key(profile,path));
 create table if not exists files_crawl_cursor (profile text primary key, path text not null);
 create table if not exists files_crawl_pending_relations (pending integer primary key check(pending=1))`)
	if err != nil {
		return err
	}
	// First-run DDL keeps the archive's startup busy timeout.
	if _, err := db.Exec("pragma busy_timeout=0"); err != nil {
		return err
	}
	return nil
}
