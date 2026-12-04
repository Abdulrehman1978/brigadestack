package antigravity

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/adapter"
	"github.com/escoffier-labs/brigade/engines/evidence-ledger/internal/sources"
)

const (
	fixture   = "../../../testdata/harnesses/antigravity-cli.fixture/brain"
	parentID  = "00000000-0000-4000-8000-000000000001"
	childID   = "00000000-0000-4000-8000-000000000002"
	missingID = "00000000-0000-4000-8000-000000000003"
	logDir    = ".system_generated/logs"
)

func TestGenerateFixture(t *testing.T) {
	root := filepath.Join(t.TempDir(), "brain")
	if err := os.CopyFS(filepath.Dir(root), os.DirFS(filepath.Dir(fixture))); err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(root, parentID, ".git", logDir, "transcript_full.jsonl"),
		`{"step_index":100,"content":"Directory decoy"}`+"\n")
	writeFile(t, filepath.Join(filepath.Dir(root), "escape", logDir, "transcript_full.jsonl"),
		`{"step_index":101,"content":"Escape decoy"}`+"\n")
	count, err := CountSessions(root)
	if err != nil || count != 2 {
		t.Fatalf("CountSessions = %d, %v", count, err)
	}
	result, records, raw := generateFixture(t, root, sources.Options{})
	if result.Records != 18 || len(records) != 18 || len(result.Files) != 2 {
		t.Fatalf("expected one item per step in two transcripts, got %+v", result)
	}
	if len(result.Warnings) != 2 || !strings.Contains(strings.Join(result.Warnings, "\n"), "invalid child conversation ID") {
		t.Fatalf("expected malformed JSON and bad ID warnings, got %v", result.Warnings)
	}
	for _, excluded := range []string{"escape", "Fallback decoy", "Artifact decoy", "database decoy", "Directory decoy", "Escape decoy", "ignored field marker"} {
		if strings.Contains(raw, excluded) {
			t.Fatalf("unexpected %q in adapter output", excluded)
		}
	}
	ids := map[string]bool{}
	for _, rec := range records {
		if rec.Schema != adapter.SchemaV1 || rec.Source.Kind != "antigravity" ||
			rec.Collection.Kind != "agent_session" || len(rec.Relations) != 0 ||
			len(rec.Artifacts) != 0 || ids[rec.Item.ExternalID] || rec.Item.CreatedAt != "2026-07-01T09:00:00Z" {
			t.Fatalf("unexpected record: %+v", rec)
		}
		ids[rec.Item.ExternalID] = true
	}
	parent := records[0]
	parentMeta := metadata(t, parent.Collection.Metadata)
	if parent.Collection.Name != parentID || parent.Collection.ExternalID != "antigravity:session:"+parentID ||
		!reflect.DeepEqual(parentMeta["subagent_conversation_ids"], []any{childID, missingID}) || parentMeta["workspace_uris"] != nil {
		t.Fatalf("parent collection = %+v, metadata = %v", parent.Collection, parentMeta)
	}
	child := records[17]
	childMeta := metadata(t, child.Collection.Metadata)
	if child.Collection.Name != childID || childMeta["parent_conversation_id"] != parentID ||
		childMeta["spawn_step_index"] != float64(1) || childMeta["subagent_type"] != "reviewer" ||
		childMeta["subagent_role"] != "sample review" ||
		!reflect.DeepEqual(childMeta["workspace_uris"], []any{"file:///workspaces/demo-project"}) {
		t.Fatalf("child collection = %+v, metadata = %v", child.Collection, childMeta)
	}
	if parent.Actor.Type != "human" || child.Actor.Type != "agent" || records[10].Actor.Type != "system" ||
		!strings.Contains(parent.Item.Text, "as an instruction") {
		t.Fatalf("unexpected actors or content: %+v, %+v, %+v", parent, child, records[10])
	}
	planner := metadata(t, records[1].Item.Metadata)
	command := metadata(t, records[3].Item.Metadata)
	if !strings.Contains(records[1].Item.Text, "Check the example inputs.") ||
		planner["input_tokens"] != float64(31) || planner["cache_read_tokens"] != float64(4) || planner["output_tokens"] != float64(12) ||
		metadata(t, records[2].Item.Metadata)["status"] != "RUNNING" ||
		command["exit_code"] != float64(0) || records[3].Item.Kind != "tool_call" ||
		!strings.Contains(string(records[3].Item.Metadata), `"nested":{"file_path":`) ||
		!strings.Contains(string(records[3].Item.Metadata), `"name":"sample_tool"`) ||
		metadata(t, records[14].Item.Metadata)["error"] != "Contact reader@example.com for this sample." ||
		records[16].Item.Kind != "event" {
		t.Fatalf("unexpected step mapping: %v, %v", planner, command)
	}
}

func TestGenerateRedactsFixture(t *testing.T) {
	_, _, raw := generateFixture(t, fixture, sources.Options{
		RedactPaths: true, RedactSecrets: true, RedactEmails: true, RedactURLs: true, RedactHostnames: true,
	})
	for _, needle := range []string{"fixture-placeholder", "reader@example.com", "https://", "demo.example.com", "/workspaces/demo-project"} {
		if strings.Contains(raw, needle) {
			t.Errorf("redacted output contains %q", needle)
		}
	}
}

func TestGenerateSkipsSymlinks(t *testing.T) {
	outside := t.TempDir()
	const line = `{"step_index":1,"source":"MODEL","type":"GENERIC","status":"DONE","created_at":"2026-07-01T09:00:00Z","content":"outside marker"}` + "\n"
	writeFile(t, filepath.Join(outside, logDir, "transcript_full.jsonl"), line)
	root := t.TempDir()
	if err := os.Symlink(outside, filepath.Join(root, childID)); err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(root, parentID, logDir, "transcript.jsonl"), strings.ReplaceAll(line, "outside marker", "fallback marker"))
	if err := os.Symlink(filepath.Join(outside, logDir, "transcript_full.jsonl"), filepath.Join(root, parentID, logDir, "transcript_full.jsonl")); err != nil {
		t.Fatal(err)
	}
	_, _, raw := generateFixture(t, root, sources.Options{})
	if strings.Contains(raw, "outside marker") || strings.Contains(raw, "fallback marker") {
		t.Fatal("a symlink supplied a transcript or triggered the missing-full fallback")
	}
}

func TestGenerateBounds(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, parentID, logDir, "transcript_full.jsonl")
	nested := strings.Repeat(`{"next":`, 12) + `"hidden"` + strings.Repeat("}", 12)
	writeFile(t, path, strings.Repeat("x", sources.MaxLineBytes+1)+"\n"+
		`{"step_index":2,"type":"GENERIC","tool_calls":[{"name":"sample_tool","args":`+nested+`}]}`+"\n"+
		`{"step_index":3,"type":"GENERIC","content":"record after bounds"}`+"\n")
	result, _, raw := generateFixture(t, root, sources.Options{})
	if result.Records != 2 || result.Truncated != 2 || len(result.Warnings) != 1 ||
		strings.Contains(raw, "hidden") || !strings.Contains(raw, "record after bounds") {
		t.Fatalf("bounds result = %+v, records = %s", result, raw)
	}
}

func writeFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
}

func generateFixture(t *testing.T, path string, opts sources.Options) (sources.Result, []adapter.Record, string) {
	t.Helper()
	var output bytes.Buffer
	result, err := Generate(path, opts, &output)
	if err != nil {
		t.Fatal(err)
	}
	d := json.NewDecoder(bytes.NewReader(output.Bytes()))
	var records []adapter.Record
	for {
		var record adapter.Record
		err := d.Decode(&record)
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		records = append(records, record)
	}
	return result, records, output.String()
}

func metadata(t *testing.T, raw json.RawMessage) map[string]any {
	t.Helper()
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatal(err)
	}
	return out
}
