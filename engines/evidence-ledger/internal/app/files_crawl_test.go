package app

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/adapter"
	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/ingest"
	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/sources"
)

func filesExporter(t *testing.T) {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("fake exporter uses POSIX shell")
	}
	dir := t.TempDir()
	body := `#!/bin/sh
for arg in "$@"; do
case "$arg" in --budget*|--max-files*) exit 2;; esac
done
if [ "$2" = "--file-list" ]; then
  if [ -n "$FILES_CRAWL_STARTS" ]; then printf "start\n" >> "$FILES_CRAWL_STARTS"; fi
  list_gate="$FILES_CRAWL_GATE"
  unset FILES_CRAWL_GATE
  while IFS= read -r path; do
    "$0" files "$path" || exit $?
    if [ "${path##*/}" = "$FILES_CRAWL_KILL_BEFORE_MARKER" ]; then
      kill -KILL "$$"
    fi
    if [ -n "$FILES_CRAWL_WARN" ] || [ -n "$FILES_CRAWL_BAD" ]; then
      printf '@MARKER_WARN@\n' "$path"
    else
      printf '@MARKER_OK@\n' "$path"
    fi
    if [ "${path##*/}" = "$FILES_CRAWL_KILL_AFTER_MARKER" ]; then
      printf '{"schema":'
      kill -KILL "$$"
    fi
  done
  if [ -n "$list_gate" ]; then
    exec 1>&-
    while [ ! -f "$list_gate" ]; do sleep 0.01; done
  fi
  exit 0
fi
path="$2"
if [ "$path" = "$FILES_CRAWL_ARGV_PATH" ]; then
  printf '%s\n' "$FILES_CRAWL_ARGV_RECORD"
  printf '{"records":1}\n' >&2
  exit 0
fi
if [ "${path##*/}" = "$FILES_CRAWL_HOLD_PATH" ]; then
  while [ ! -f "$FILES_CRAWL_HOLD_GATE" ]; do sleep 0.01; done
fi
if [ -n "$FILES_CRAWL_REJECT" ] && [ "${path##*/}" = "000.txt" ]; then
  printf 'invalid record\n'
  exit 0
fi
if [ -n "$FILES_CRAWL_REWRITE" ]; then printf "later" > "$path"; fi
if [ -n "$FILES_CRAWL_ATTEMPTS" ]; then printf "attempt\n" >> "$FILES_CRAWL_ATTEMPTS"; fi
if [ -n "$FILES_CRAWL_SLOW" ] && [ "${path##*/}" = "001.txt" ]; then exec sleep 5; fi
relations=''
if [ -n "$FILES_CRAWL_RELATIONS" ]; then
  case "${path##*/}" in
    000.txt) target="${path%/*}/001.txt" ;;
    *) target="${path%/*}/000.txt" ;;
  esac
  relations=$(printf ',"relations":[{"target_external_id":"%s","type":"references"}]' "$target")
fi
printf '{"schema":"@SCHEMA@","source":{"kind":"files","name":"files"},"collection":{"external_id":"fixture","kind":"files","name":"fixture"},"item":{"external_id":"%s","kind":"file","created_at":"2026-01-01T00:00:00Z","text":"fixture"},"raw":{"format":"text","path":"%s"}%s}\n' "$path" "$path" "$relations"
if [ -n "$FILES_CRAWL_EMIT_SLOW" ]; then exec sleep 5; fi
if [ -n "$FILES_CRAWL_GATE" ]; then
exec 1>&-
while [ ! -f "$FILES_CRAWL_GATE" ]; do sleep 0.01; done
fi
if [ -n "$FILES_CRAWL_WARN" ]; then printf '{"warnings":["fixture warning"]}\n' >&2; fi
if [ "${path##*/}" = "001.txt" ]; then
if [ -n "$FILES_CRAWL_TRUNCATED" ]; then printf '{"schema":'; exit 1; fi
if [ -n "$FILES_CRAWL_SLOW_FRAGMENT" ]; then printf '{"schema":'; exec sleep 5; fi
fi
if [ -n "$FILES_CRAWL_BAD" ]; then printf 'invalid record\n'; fi
if [ -z "$FILES_CRAWL_WARN" ]; then printf '{"path":"%s","records":1}\n' "$path" >&2; fi
`
	body = strings.Replace(body, "@SCHEMA@", adapter.SchemaV1, 1)
	marker := func(warnings int) string {
		var buf bytes.Buffer
		scan := sources.FileScan{Path: "%s", Records: 1, Warnings: warnings}
		if err := ingest.WriteSourceScanSentinel(&buf, scan); err != nil {
			t.Fatal(err)
		}
		return strings.TrimSuffix(buf.String(), "\n")
	}
	body = strings.NewReplacer("@MARKER_WARN@", marker(1), "@MARKER_OK@", marker(0)).Replace(body)
	if err := os.WriteFile(filepath.Join(dir, "sourceharvest"), []byte(body), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
}

func TestFilesCrawlBatchesColdFilesInOneExporter(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, name := range []string{"000.txt", "001.txt", "002.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	starts := filepath.Join(t.TempDir(), "starts")
	t.Setenv("FILES_CRAWL_STARTS", starts)
	got := runJSON(t, "crawl", "files", root, "--json")
	if got["files_parsed"] != float64(3) || got["inserted_items"] != float64(3) {
		t.Fatalf("cold batch: %v", got)
	}
	data, err := os.ReadFile(starts)
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Count(data, []byte("start\n")) != 1 {
		t.Fatalf("exporter starts = %q, want one", data)
	}
}

func TestFilesCrawlRetriesTruncatedExport(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, name := range []string{"000.txt", "001.txt", "002.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("FILES_CRAWL_TRUNCATED", "1")
	got := runJSON(t, "crawl", "files", root, "--json")
	if got["complete"] != true || got["files_parsed"] != float64(1) || got["inserted_items"] != float64(1) {
		t.Fatalf("interrupted batch did not retain its completed prefix: %v", got)
	}
	t.Setenv("FILES_CRAWL_TRUNCATED", "")
	got = runJSON(t, "crawl", "files", root, "--json")
	if got["complete"] != true || got["files_parsed"] != float64(2) || got["inserted_items"] != float64(2) {
		t.Fatalf("retry did not import the incomplete suffix: %v", got)
	}
}

func TestFilesCrawlResolvesRelationsAfterKilledExporter(t *testing.T) {
	filesExporter(t)
	t.Setenv("FILES_CRAWL_RELATIONS", "1")
	root := t.TempDir()
	for _, name := range []string{"000.txt", "001.txt", "002.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	relations := func(t *testing.T) string {
		t.Helper()
		db, _, err := openMigrated()
		if err != nil {
			t.Fatal(err)
		}
		defer db.Close()
		var edges string
		err = db.QueryRow(`select coalesce(group_concat(edge, '|'), '') from (
			select source.external_id || ' -> ' || coalesce(target.external_id, '<unresolved>') as edge
			from relations join items source on source.id = source_item_id
			left join items target on target.id = target_item_id order by edge
		)`).Scan(&edges)
		if err != nil {
			t.Fatal(err)
		}
		return edges
	}
	withTempHome(t)
	runJSON(t, "crawl", "files", root, "--json")
	want := relations(t)
	if strings.Count(want, " -> ") != 3 || strings.Contains(want, "<unresolved>") {
		t.Fatalf("clean crawl should resolve all three relations: %s", want)
	}
	for _, tc := range []struct {
		name, killEnv, file string
		completed           float64
	}{
		{"unfinished suffix", "FILES_CRAWL_KILL_BEFORE_MARKER", "001.txt", 1},
		{"all files cached", "FILES_CRAWL_KILL_AFTER_MARKER", "002.txt", 3},
	} {
		t.Run(tc.name, func(t *testing.T) {
			withTempHome(t)
			t.Setenv(tc.killEnv, tc.file)
			start := runJSON(t, "crawl", "files", root, "--json")
			if start["files_parsed"] != tc.completed || start["inserted_items"] != tc.completed {
				t.Fatalf("interrupted crawl did not retain exactly the completed files: %v", start)
			}
			db, _, err := openMigrated()
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close()
			var imports int
			if err := db.QueryRow("select count(*) from imports").Scan(&imports); err != nil || imports != 0 {
				t.Fatalf("interrupted stream wrote an import audit row: count=%d err=%v", imports, err)
			}
			t.Setenv(tc.killEnv, "")
			resume := runJSON(t, "crawl", "files", root, "--json")
			if resume["files_parsed"] != 3-tc.completed || resume["files_skipped"] != tc.completed {
				t.Fatalf("resumed crawl did not reuse completed markers: %v", resume)
			}
			if got := relations(t); got != want {
				t.Fatalf("resumed relations = %s, want %s", got, want)
			}
		})
	}
}

func TestFilesCrawlCompletionWritesRollBackTogether(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "000.txt"), []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	db, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := prepareFilesCrawlDB(db); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`create trigger fixture_fail_cursor before insert on files_crawl_cursor
		begin select raise(abort, 'fixture cursor write failed'); end`); err != nil {
		t.Fatal(err)
	}
	var out, errw bytes.Buffer
	if code := cmdCrawlFiles([]string{root, "--json"}, &out, &errw); code != 1 ||
		!strings.Contains(errw.String(), "fixture cursor write failed") {
		t.Fatalf("crawl did not report the checkpoint failure: code=%d output=%s error=%s", code, &out, &errw)
	}
	var items, scans, cache, cursors int
	err = db.QueryRow(`select (select count(*) from items), (select count(*) from source_scans),
		(select count(*) from files_crawl_cache), (select count(*) from files_crawl_cursor)`).
		Scan(&items, &scans, &cache, &cursors)
	if err != nil || items != 1 || scans != 0 || cache != 0 || cursors != 0 {
		t.Fatalf("expected only the item commit: items=%d scans=%d cache=%d cursors=%d err=%v", items, scans, cache, cursors, err)
	}
}

func TestFilesCrawlTimeoutBeforeFirstMarkerKeepsQueuedFile(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, name := range []string{"001.txt", "z.bin"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("FILES_CRAWL_SLOW", "1")
	stopped := runJSON(t, "crawl", "files", root, "--budget", "300ms", "--json")
	if stopped["complete"] != false || stopped["resume_cursor"] == filepath.Join(root, "z.bin") {
		t.Fatalf("timeout advanced past an uncommitted file: %v", stopped)
	}
	t.Setenv("FILES_CRAWL_SLOW", "")
	resumed := runJSON(t, "crawl", "files", root, "--json")
	if resumed["complete"] != true || resumed["files_parsed"] != float64(1) || resumed["inserted_items"] != float64(1) {
		t.Fatalf("resume did not import the queued file: %v", resumed)
	}
}

func TestFilesCrawlImporterRejectionLeavesOnlyThatFileUncached(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, name := range []string{"000.txt", "001.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("FILES_CRAWL_REJECT", "1")
	first := runJSON(t, "crawl", "files", root, "--json")
	if first["files_parsed"] != float64(1) || first["inserted_items"] != float64(1) ||
		!strings.Contains(fmt.Sprint(first["warnings"]), "export incomplete") {
		t.Fatalf("importer rejection was treated as a clean export: %v", first)
	}
	t.Setenv("FILES_CRAWL_REJECT", "")
	retry := runJSON(t, "crawl", "files", root, "--json")
	if retry["files_parsed"] != float64(1) || retry["inserted_items"] != float64(1) {
		t.Fatalf("rejected file did not replay: %v", retry)
	}
}

func TestFilesCrawlBusyRetryCountsEachCompletedFileOnce(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, name := range []string{"000.txt", "001.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	holder, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer holder.Close()
	if err := prepareFilesCrawlDB(holder); err != nil {
		t.Fatal(err)
	}
	holder.SetMaxOpenConns(1)
	gate, starts := filepath.Join(root, "gate"), filepath.Join(root, "starts")
	t.Setenv("FILES_CRAWL_HOLD_PATH", "001.txt")
	t.Setenv("FILES_CRAWL_HOLD_GATE", gate)
	t.Setenv("FILES_CRAWL_STARTS", starts)
	released := make(chan error, 1)
	go func() {
		waitFor := func(ready func() (bool, error)) error {
			for deadline := time.Now().Add(2 * time.Second); time.Now().Before(deadline); {
				done, err := ready()
				if done || err != nil {
					return err
				}
				time.Sleep(time.Millisecond)
			}
			return fmt.Errorf("fixture event did not arrive before deadline")
		}
		if err := waitFor(func() (bool, error) {
			var count int
			err := holder.QueryRow("select count(*) from files_crawl_cache").Scan(&count)
			return count == 1, err
		}); err != nil {
			released <- err
			return
		}
		if _, err := holder.Exec("BEGIN IMMEDIATE"); err != nil {
			released <- err
			return
		}
		err := os.WriteFile(gate, nil, 0600)
		if err == nil {
			err = waitFor(func() (bool, error) {
				data, err := os.ReadFile(starts)
				return bytes.Count(data, []byte("start\n")) >= 2, err
			})
		}
		_, rollbackErr := holder.Exec("ROLLBACK")
		released <- errors.Join(err, rollbackErr)
	}()
	got := runJSON(t, "crawl", "files", root, "--budget", "5s", "--json")
	if err := <-released; err != nil {
		t.Fatal(err)
	}
	if got["complete"] != true || got["files_parsed"] != float64(2) || got["inserted_items"] != float64(2) {
		t.Fatalf("retry counted a marked file more than once: %v", got)
	}
}

func TestFilesCrawlPreservesNewlinesInFileNames(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	path := filepath.Join(root, "a\nb.txt")
	if err := os.WriteFile(path, []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	record := fmt.Sprintf(`{"schema":%q,"source":{"kind":"files","name":"files"},"collection":{"external_id":"fixture","kind":"files","name":"fixture"},"item":{"external_id":%q,"kind":"file","text":"fixture"},"raw":{"format":"text","path":%q}}`, adapter.SchemaV1, path, path)
	t.Setenv("FILES_CRAWL_ARGV_PATH", path)
	t.Setenv("FILES_CRAWL_ARGV_RECORD", record)
	got := runJSON(t, "crawl", "files", root, "--json")
	if got["complete"] != true || got["files_parsed"] != float64(1) || got["inserted_items"] != float64(1) {
		t.Fatalf("crawl split the newline path: %v", got)
	}
	warm := runJSON(t, "crawl", "files", root, "--json")
	if warm["files_skipped"] != float64(1) {
		t.Fatalf("newline path was not cached: %v", warm)
	}
}

func TestFilesCrawlTimeoutMidRecord(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, name := range []string{"000.txt", "001.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("FILES_CRAWL_SLOW_FRAGMENT", "1")
	got := runJSON(t, "crawl", "files", root, "--budget", "500ms", "--json")
	if got["complete"] != false || got["resume_cursor"] != filepath.Join(root, "000.txt") ||
		got["inserted_items"] != float64(1) || strings.Contains(fmt.Sprint(got["warnings"]), "truncated final record") {
		t.Fatalf("budget expiry lost the timeout result: %v", got)
	}
	t.Setenv("FILES_CRAWL_SLOW_FRAGMENT", "")
	got = runJSON(t, "crawl", "files", root, "--json")
	if got["complete"] != true || got["files_parsed"] != float64(1) {
		t.Fatalf("resume after budget expiry: %v", got)
	}
}

func TestFilesCrawlResumesAndSkipsUnchanged(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for i := 0; i < 31; i++ {
		if err := os.WriteFile(filepath.Join(root, fmt.Sprintf("%03d.txt", i)), []byte("first"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	// A directory and similarly named sibling expose full-path sorting mistakes.
	if err := os.Mkdir(filepath.Join(root, "a"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"a/z.txt", "a.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("first"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	total := 0
	for runs := 0; runs < 10; runs++ {
		got := runJSON(t, "crawl", "files", root, "--max-files", "7", "--json")
		total += int(got["files_parsed"].(float64))
		if got["complete"] == true {
			break
		}
		if got["resume_cursor"] == "" || got["status"] != "complete" {
			t.Fatalf("missing successful checkpoint: %v", got)
		}
	}
	if total != 33 {
		t.Fatalf("parsed %d, want 33", total)
	}
	got := runJSON(t, "crawl", "files", root, "--max-files", "1", "--out", "-", "--json")
	if got["files_parsed"] != float64(0) || got["files_skipped"] != float64(33) || got["complete"] != true {
		t.Fatalf("unchanged: %v", got)
	}
	path := filepath.Join(root, "000.txt")
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("other"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, info.ModTime(), info.ModTime()); err != nil {
		t.Fatal(err)
	}
	got = runJSON(t, "crawl", "files", root, "--json")
	if got["files_parsed"] != float64(1) {
		t.Fatalf("same-stat edit missed: %v", got)
	}
	got = runJSON(t, "crawl", "files", root, "--collection", "other", "--json")
	if got["files_parsed"] != float64(33) {
		t.Fatalf("collection reused cache: %v", got)
	}
}

func TestFilesCrawlTimeoutRetainsProgress(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for i := 0; i < 3; i++ {
		if err := os.WriteFile(filepath.Join(root, fmt.Sprintf("%03d.txt", i)), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("FILES_CRAWL_SLOW", "1")
	got := runJSON(t, "crawl", "files", root, "--budget", "300ms", "--json")
	if got["complete"] != false || !strings.HasSuffix(got["resume_cursor"].(string), "000.txt") || got["inserted_items"] != float64(1) {
		t.Fatalf("timeout lost checkpoint: %v", got)
	}
	t.Setenv("FILES_CRAWL_SLOW", "")
	got = runJSON(t, "crawl", "files", root, "--json")
	if got["complete"] != true || got["files_parsed"] != float64(2) {
		t.Fatalf("resume: %v", got)
	}
	got = runJSON(t, "crawl", "files", root, "--json")
	if got["files_skipped"] != float64(3) {
		t.Fatalf("replayed committed file: %v", got)
	}
}

func TestFilesCrawlSafety(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	for _, dir := range []string{".private", "backups", "node_modules"} {
		if err := os.Mkdir(filepath.Join(root, dir), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root, dir, "hidden.txt"), []byte("private"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"good.txt", "secret.bak.txt", "backup.txt", ".secret.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink(filepath.Join(root, "good.txt"), filepath.Join(root, "link.txt")); err != nil {
		t.Fatal(err)
	}
	f, err := os.Create(filepath.Join(root, "huge.txt"))
	if err != nil {
		t.Fatal(err)
	}
	if err := f.Truncate(filesCrawlMaxBytes + 1); err != nil {
		t.Fatal(err)
	}
	f.Close()
	got := runJSON(t, "crawl", "files", root, "--json")
	if got["files_parsed"] != float64(1) || got["complete"] != false {
		t.Fatalf("safety batch did not stop before advancing past its pending file: %v", got)
	}
	got = runJSON(t, "crawl", "files", root, "--json")
	if got["files_parsed"] != float64(0) || got["complete"] != true || len(got["warnings"].([]any)) != 1 {
		t.Fatalf("safety warning did not advance on resume: %v", got)
	}
}

func TestFilesCrawlCommittedCounts(t *testing.T) {
	for _, mode := range []string{"EMIT_SLOW", "WARN", "BAD"} {
		t.Run(mode, func(t *testing.T) {
			withTempHome(t)
			filesExporter(t)
			root := t.TempDir()
			if err := os.WriteFile(filepath.Join(root, "one.txt"), []byte("fixture"), 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("FILES_CRAWL_"+mode, "1")
			got := runJSON(t, "crawl", "files", root, "--budget", "500ms", "--json")
			wantInserted := float64(1)
			if mode == "EMIT_SLOW" {
				wantInserted = 0
			}
			if got["inserted_items"] != wantInserted {
				t.Fatalf("committed insert count: %v", got)
			}
			db, _, err := openMigrated()
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close()
			var items, cached int
			if err := db.QueryRow("select count(*) from items").Scan(&items); err != nil {
				t.Fatal(err)
			}
			if err := db.QueryRow("select count(*) from files_crawl_cache").Scan(&cached); err != nil {
				t.Fatal(err)
			}
			if items != int(wantInserted) || cached != 0 {
				t.Fatalf("items=%d cached=%d", items, cached)
			}
			if mode == "EMIT_SLOW" && got["complete"] != false {
				t.Fatalf("expected bounded result: %v", got)
			}
		})
	}
}

func TestFilesCrawlUnreadablePaths(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	badFile := filepath.Join(root, "a.txt")
	badDir := filepath.Join(root, "b")
	if err := os.WriteFile(badFile, []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(badDir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(badDir, "hidden.txt"), []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "z.txt"), []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	denied := true
	walk := func(root string, visit fs.WalkDirFunc) error {
		return filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
			if denied && path == badDir {
				if err := visit(path, d, nil); err != nil {
					return err
				}
				return visit(path, d, fs.ErrPermission)
			}
			return visit(path, d, err)
		})
	}
	open := func(path string) (*os.File, error) {
		if denied && path == badFile {
			return nil, fs.ErrPermission
		}
		return os.Open(path)
	}
	for i := 0; i < 2; i++ {
		var out, errw bytes.Buffer
		if code := crawlFiles([]string{root, "--max-files", "1", "--json"}, &out, &errw, walk, open); code != 0 {
			t.Fatalf("crawl failed: %s", &errw)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatal(err)
		}
		if got["complete"] != true || len(got["warnings"].([]any)) != 2 {
			t.Fatalf("unreadable paths blocked traversal: %v", got)
		}
	}
	denied = false
	got := runJSON(t, "crawl", "files", root, "--json")
	if got["files_parsed"] != float64(2) {
		t.Fatalf("unreadable paths were cached: %v", got)
	}
}

func TestFilesCrawlDryRunBudgetFlags(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	t.Chdir(root)
	got := runJSON(t, "crawl", "files", "budget", "--budget=1s", "--max-files", "2", "--dry-run", "--json")
	if got["dry_run"] != true {
		t.Fatalf("dry run: %v", got)
	}
}

func TestFilesCrawlSourceScans(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	path := filepath.Join(t.TempDir(), "one.txt")
	if err := os.WriteFile(path, []byte("first"), 0600); err != nil {
		t.Fatal(err)
	}
	runJSON(t, "crawl", "files", path, "--json")
	db, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	assertScan := func(changed bool) {
		t.Helper()
		diff, err := scanDiff(db, path)
		if err != nil {
			t.Fatal(err)
		}
		if diff["known"] != true || diff["changed"] != changed || diff["records_generated"] != 1 {
			t.Fatalf("scan: %v", diff)
		}
		scans, err := changedScans(db, "files")
		if err != nil {
			t.Fatal(err)
		}
		want := 0
		if changed {
			want = 1
		}
		if len(scans) != want {
			t.Fatalf("changed scans: %v", scans)
		}
	}
	assertScan(false)
	if err := os.WriteFile(path, []byte("later"), 0600); err != nil {
		t.Fatal(err)
	}
	assertScan(true)
	runJSON(t, "crawl", "files", path, "--json")
	assertScan(false)
}

func TestFilesCrawlExporterStartFailure(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	binary, err := exec.LookPath("sourceharvest")
	if err != nil {
		t.Fatal(err)
	}
	// LookPath accepts this executable, but Start cannot load its interpreter.
	if err := os.WriteFile(binary, []byte("#!/missing-fixture-interpreter\n"), 0700); err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	for _, name := range []string{"a.txt", "b.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	var out, errw bytes.Buffer
	if code := cmdCrawlFiles([]string{root, "--json"}, &out, &errw); code != 1 {
		t.Fatalf("start failure returned %d: %s %s", code, &out, &errw)
	}
	if !strings.Contains(errw.String(), "crawl files:") {
		t.Fatalf("missing diagnostic: %s", &errw)
	}
	db, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var count int
	if err := db.QueryRow("select count(*) from files_crawl_cursor").Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 0 {
		t.Fatalf("start failure checkpointed %d cursors", count)
	}
}

func TestFilesCrawlAncestorErrorKeepsCursor(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	dir := filepath.Join(root, "a")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"a/one.txt", "a/two.txt", "z.txt"} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	first := runJSON(t, "crawl", "files", root, "--max-files", "1", "--json")
	walk := func(root string, visit fs.WalkDirFunc) error {
		return filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
			if path == dir {
				if err := visit(path, d, nil); err != nil {
					return err
				}
				return visit(path, d, fs.ErrPermission)
			}
			if path == filepath.Join(root, "z.txt") {
				return fmt.Errorf("fixture stop after ancestor")
			}
			return visit(path, d, err)
		})
	}
	var out, errw bytes.Buffer
	if code := crawlFiles([]string{root, "--json"}, &out, &errw, walk, os.Open); code != 1 {
		t.Fatalf("expected fixture stop: %s", &errw)
	}
	db, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var cursor string
	if err := db.QueryRow("select path from files_crawl_cursor").Scan(&cursor); err != nil {
		t.Fatal(err)
	}
	if cursor != first["resume_cursor"] {
		t.Fatalf("cursor regressed: %q, was %v", cursor, first["resume_cursor"])
	}
}

func TestFilesCrawlBusyRetry(t *testing.T) {
	for _, persistent := range []bool{false, true} {
		t.Run(fmt.Sprint(persistent), func(t *testing.T) {
			withTempHome(t)
			filesExporter(t)
			root := t.TempDir()
			for _, name := range []string{"a.txt", "b.txt"} {
				if err := os.WriteFile(filepath.Join(root, name), []byte("fixture"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			first := runJSON(t, "crawl", "files", root, "--max-files", "1", "--json")
			holder, _, err := openMigrated()
			if err != nil {
				t.Fatal(err)
			}
			defer holder.Close()
			holder.SetMaxOpenConns(1)
			marker := filepath.Join(t.TempDir(), "attempts")
			t.Setenv("FILES_CRAWL_ATTEMPTS", marker)
			locked := false
			released := make(chan error, 1)
			open := func(path string) (*os.File, error) {
				if path == filepath.Join(root, "b.txt") && !locked {
					if _, err := holder.Exec("BEGIN IMMEDIATE"); err != nil {
						return nil, err
					}
					locked = true
					if !persistent {
						go func() {
							// Release only after a fresh exporter proves the first import retried.
							deadline := time.Now().Add(2 * time.Second)
							for time.Now().Before(deadline) {
								data, _ := os.ReadFile(marker)
								if bytes.Count(data, []byte("attempt\n")) >= 2 {
									break
								}
								time.Sleep(time.Millisecond)
							}
							_, err := holder.Exec("ROLLBACK")
							released <- err
						}()
					}
				}
				return os.Open(path)
			}
			budget := "3s"
			if persistent {
				budget = "250ms"
			}
			var out, errw bytes.Buffer
			started := time.Now()
			code := crawlFiles([]string{root, "--budget", budget, "--json"}, &out, &errw, filepath.WalkDir, open)
			elapsed := time.Since(started)
			if persistent {
				if _, err := holder.Exec("ROLLBACK"); err != nil {
					t.Fatal(err)
				}
			} else if err := <-released; err != nil {
				t.Fatal(err)
			}
			if code != 0 {
				t.Fatalf("busy crawl code=%d: %s", code, &errw)
			}
			var got map[string]any
			if err := json.Unmarshal(out.Bytes(), &got); err != nil {
				t.Fatal(err)
			}
			attempts, err := os.ReadFile(marker)
			if err != nil {
				t.Fatal(err)
			}
			if bytes.Count(attempts, []byte("attempt\n")) < 2 {
				t.Fatalf("exporter was not restarted: %s", attempts)
			}
			wantItems, wantParsed := 2, float64(1)
			if persistent {
				wantItems, wantParsed = 1, 0
				if elapsed > time.Second {
					t.Fatalf("busy wait exceeded budget: %s", elapsed)
				}
				if got["complete"] != false || got["resume_cursor"] != first["resume_cursor"] {
					t.Fatalf("busy stop skipped file: %v", got)
				}
				warning := fmt.Sprint(got["warnings"])
				if !strings.Contains(warning, "stopped on a busy archive") || !strings.Contains(warning, "holder-diagnosis:") || !strings.Contains(warning, "db=") || strings.Contains(warning, fmt.Sprint(math.MaxInt)) {
					t.Fatalf("missing lock diagnosis: %v", got)
				}
				var cursor string
				if err := holder.QueryRow("select path from files_crawl_cursor").Scan(&cursor); err != nil {
					t.Fatal(err)
				}
				if cursor != first["resume_cursor"] {
					t.Fatalf("persisted cursor advanced: %s", cursor)
				}
			} else if got["complete"] != true {
				t.Fatalf("retry did not finish: %v", got)
			}
			if got["files_parsed"] != wantParsed || got["inserted_items"] != wantParsed {
				t.Fatalf("retry counts: %v", got)
			}
			var items, cached int
			if err := holder.QueryRow("select count(*) from items").Scan(&items); err != nil {
				t.Fatal(err)
			}
			if err := holder.QueryRow("select count(*) from files_crawl_cache").Scan(&cached); err != nil {
				t.Fatal(err)
			}
			if items != wantItems || cached != wantItems {
				t.Fatalf("items=%d cache=%d want=%d", items, cached, wantItems)
			}
			if persistent {
				resumed := runJSON(t, "crawl", "files", root, "--json")
				if resumed["files_parsed"] != float64(1) || resumed["inserted_items"] != float64(1) || resumed["complete"] != true {
					t.Fatalf("resume: %v", resumed)
				}
			}
		})
	}
}

func TestFilesCrawlScanUsesCrawlDigest(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	path := filepath.Join(t.TempDir(), "one.txt")
	if err := os.WriteFile(path, []byte("first"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FILES_CRAWL_REWRITE", "1")
	runJSON(t, "crawl", "files", path, "--json")
	db, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	diff, err := scanDiff(db, path)
	if err != nil {
		t.Fatal(err)
	}
	if diff["changed"] != true {
		t.Fatalf("scan used post-export content: %v", diff)
	}
}

func TestFilesCrawlFirstTablesBusy(t *testing.T) {
	withTempHome(t)
	db, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	holder, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer holder.Close()
	holder.SetMaxOpenConns(1)
	if _, err := holder.Exec("BEGIN IMMEDIATE"); err != nil {
		t.Fatal(err)
	}
	released := make(chan error, 1)
	go func() {
		time.Sleep(150 * time.Millisecond)
		_, err := holder.Exec("ROLLBACK")
		released <- err
	}()
	err = prepareFilesCrawlDB(db)
	releaseErr := <-released
	if releaseErr != nil {
		t.Fatal(releaseErr)
	}
	if err != nil {
		t.Fatalf("first crawl tables failed under writer contention: %v", err)
	}
	var tables int
	if err := db.QueryRow("select count(*) from sqlite_master where name in ('files_crawl_cache', 'files_crawl_cursor')").Scan(&tables); err != nil {
		t.Fatal(err)
	}
	if tables != 2 {
		t.Fatalf("created %d crawl tables", tables)
	}
	var timeout int
	if err := db.QueryRow("pragma busy_timeout").Scan(&timeout); err != nil {
		t.Fatal(err)
	}
	if timeout != 0 {
		t.Fatalf("crawl busy timeout = %d", timeout)
	}
}

type filesCrawlBusyError struct{}

func (filesCrawlBusyError) Error() string { return "fixture busy" }
func (filesCrawlBusyError) Code() int     { return 5 }

func TestFilesCrawlBusyErrorActualAttempts(t *testing.T) {
	now := time.Now()
	calls := 0
	err := ingest.RetryOnBusy(func() error { calls++; now = now.Add(time.Second); return filesCrawlBusyError{} }, ingest.BusyRetryOptions{
		Attempts: math.MaxInt, MaxTotalWait: time.Millisecond, Now: func() time.Time { return now },
	})
	if calls != 1 || !strings.Contains(err.Error(), "after 1 attempts") || strings.Contains(err.Error(), fmt.Sprint(math.MaxInt)) {
		t.Fatalf("incorrect bounded retry count: calls=%d error=%v", calls, err)
	}
}

func TestFilesCrawlBusyCacheDeleteDoesNotRepeatWarnings(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "one.txt"), []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	holder, _, err := openMigrated()
	if err != nil {
		t.Fatal(err)
	}
	defer holder.Close()
	holder.SetMaxOpenConns(1)
	gate := filepath.Join(t.TempDir(), "exporter-exit")
	attempts := filepath.Join(t.TempDir(), "attempts")
	t.Setenv("FILES_CRAWL_GATE", gate)
	t.Setenv("FILES_CRAWL_ATTEMPTS", attempts)
	t.Setenv("FILES_CRAWL_WARN", "1")
	released := make(chan error, 1)
	go func() {
		deadline := time.Now().Add(2 * time.Second)
		for {
			var items int
			err := holder.QueryRow("select count(*) from items").Scan(&items)
			if err != nil {
				released <- err
				return
			}
			if items == 1 {
				break
			}
			if time.Now().After(deadline) {
				released <- fmt.Errorf("import did not commit before exporter exit")
				return
			}
			time.Sleep(time.Millisecond)
		}
		// The importer committed, but Wait is blocked on the exporter gate.
		if _, err := holder.Exec("BEGIN IMMEDIATE"); err != nil {
			released <- err
			return
		}
		if err := os.WriteFile(gate, nil, 0600); err != nil {
			holder.Exec("ROLLBACK")
			released <- err
			return
		}
		time.Sleep(150 * time.Millisecond)
		_, err := holder.Exec("ROLLBACK")
		released <- err
	}()
	got := runJSON(t, "crawl", "files", root, "--budget", "3s", "--json")
	if err := <-released; err != nil {
		t.Fatal(err)
	}
	warnings := got["warnings"].([]any)
	if len(warnings) != 2 || warnings[0] != "fixture warning" || !strings.Contains(fmt.Sprint(warnings[1]), "export incomplete") || got["complete"] != true {
		t.Fatalf("cache delete repeated warnings or stopped early: %v", got)
	}
	data, err := os.ReadFile(attempts)
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Count(data, []byte("attempt\n")) != 1 {
		t.Fatalf("cache delete restarted export: %s", data)
	}
	var cached int
	if err := holder.QueryRow("select count(*) from files_crawl_cache").Scan(&cached); err != nil {
		t.Fatal(err)
	}
	if cached != 0 {
		t.Fatalf("warned file cached: %d", cached)
	}
}

func TestFilesCrawlOverlappingProfilesShareCache(t *testing.T) {
	withTempHome(t)
	filesExporter(t)
	root := t.TempDir()
	path := filepath.Join(root, "note.txt")
	write := func(body string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("version A")
	if got := runJSON(t, "crawl", "files", root, "--glob", "*.txt", "--json"); got["files_parsed"] != float64(1) {
		t.Fatalf("first crawl: %v", got)
	}
	write("version B")
	if got := runJSON(t, "crawl", "files", root, "--glob", "*.txt,*.md", "--json"); got["files_parsed"] != float64(1) {
		t.Fatalf("second profile: %v", got)
	}
	write("version A")
	// The archive now holds B, so the first profile must import A again.
	if got := runJSON(t, "crawl", "files", root, "--glob", "*.txt", "--json"); got["files_parsed"] != float64(1) {
		t.Fatalf("stale profile cache skipped a changed archive: %v", got)
	}
}
