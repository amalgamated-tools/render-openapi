// Command replay-go feeds every replayable exchange that conformance/replay_server.py serves to the
// Go client that oapi-codegen generates from openapi.json, and reports which operations' recorded
// responses the client can't decode. It's the Go counterpart of replay_python.py, except that the
// responses come over HTTP from the replay server, so the generated package is used only through
// its exported Parse<Operation>Response functions.
//
// Usage: replay-go [-base http://127.0.0.1:8787] [-out replay_go.json] [-expect N]
//
//	replay-go -check-spec openapi.json
//
// It exits 1 if a response fails to decode, a request misses the recording, or (with -expect) the
// number of operations decoded isn't N. With -check-spec it replays nothing, and exits 1 unless every
// operation in the spec has its own parse function.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"sort"
	"strconv"
	"strings"

	"render-openapi/replay-go/render"
)

// exchange is one entry of the replay server's /__replay/exchanges index.
type exchange struct {
	Index       int                        `json:"index"`
	OperationID string                     `json:"operationId"`
	Method      string                     `json:"method"`
	Template    string                     `json:"template"`
	Path        string                     `json:"path"`
	Query       map[string]json.RawMessage `json:"query"`
	BodyKind    string                     `json:"bodyKind"`
	Replayable  bool                       `json:"replayable"`
}

// goName is oapi-codegen's name for an operation: `list-services` and `listServices` both become
// `ListServices`.
func goName(operationID string) string {
	var b strings.Builder
	for _, part := range strings.Split(operationID, "-") {
		if part != "" {
			b.WriteString(strings.ToUpper(part[:1]) + part[1:])
		}
	}
	return b.String()
}

// checkSpec confirms that goName leads each of the spec's operations to a parse function of its own,
// and that no parse function is left over. It returns the number of operations.
func checkSpec(path string) (int, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return 0, err
	}
	var spec struct {
		Paths map[string]map[string]json.RawMessage `json:"paths"`
	}
	if err := json.Unmarshal(raw, &spec); err != nil {
		return 0, err
	}
	var problems []string
	ids := map[string]string{} // Go name -> operationId
	for _, item := range spec.Paths {
		for _, member := range item {
			var op struct {
				OperationID string `json:"operationId"`
			}
			// A path's `parameters` is a list, not an operation.
			if json.Unmarshal(member, &op) != nil || op.OperationID == "" {
				continue
			}
			name := goName(op.OperationID)
			if other, taken := ids[name]; taken {
				problems = append(problems, fmt.Sprintf("%s and %s are both %s", other, op.OperationID, name))
			}
			ids[name] = op.OperationID
			if _, ok := render.Parsers[name]; !ok {
				problems = append(problems, fmt.Sprintf("%s has no Parse%sResponse", op.OperationID, name))
			}
		}
	}
	for name := range render.Parsers {
		if _, ok := ids[name]; !ok {
			problems = append(problems, fmt.Sprintf("Parse%sResponse matches no operationId", name))
		}
	}
	if len(problems) > 0 {
		sort.Strings(problems)
		return 0, fmt.Errorf("the spec's operations and the parse functions don't match:\n  %s", strings.Join(problems, "\n  "))
	}
	return len(ids), nil
}

// queryValues turns a recorded query value into what a client sends, the way the replay server
// expects it: a list as repeated parameters, a bool as true or false, null as an empty value.
func queryValues(raw json.RawMessage) ([]string, error) {
	var v any
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.UseNumber()
	if err := dec.Decode(&v); err != nil {
		return nil, err
	}
	var out []string
	var add func(any)
	add = func(v any) {
		switch x := v.(type) {
		case []any:
			for _, item := range x {
				add(item)
			}
		case bool:
			out = append(out, strconv.FormatBool(x))
		case nil:
			out = append(out, "")
		case json.Number:
			out = append(out, x.String())
		case string:
			out = append(out, x)
		default:
			b, _ := json.Marshal(x)
			out = append(out, string(b))
		}
	}
	add(v)
	return out, nil
}

func getJSON(client *http.Client, u string, dest any) error {
	resp, err := client.Get(u)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("GET %s: %s", u, resp.Status)
	}
	return json.NewDecoder(resp.Body).Decode(dest)
}

// checkDecoded reports a body that the parse function left undecoded. It returns no error for a
// status or content type the spec doesn't declare; it only leaves the response's JSON<status> field
// unset, or has no such field.
func checkDecoded(parsed any, resp *http.Response, bodyKind string) error {
	field := reflect.ValueOf(parsed).Elem().FieldByName(fmt.Sprintf("JSON%d", resp.StatusCode))
	switch {
	case bodyKind == "json" && !field.IsValid():
		return fmt.Errorf("not decoded: the spec declares no JSON body for status %d", resp.StatusCode)
	case bodyKind == "json" && field.IsNil():
		return fmt.Errorf("not decoded: a JSON body served as %q", resp.Header.Get("Content-Type"))
	case bodyKind == "empty" && field.IsValid() && field.IsNil():
		return fmt.Errorf("the spec declares a JSON body for status %d, but it was empty", resp.StatusCode)
	}
	return nil
}

// replay requests one exchange, pinned by index, and decodes the response with the operation's
// generated parse function.
func replay(client *http.Client, base string, ex exchange, parse render.Parser) error {
	u, err := url.Parse(base + "/v1")
	if err != nil {
		return err
	}
	u.Path += ex.Path // recorded unescaped; URL.String escapes it
	q := url.Values{}
	for name, raw := range ex.Query {
		vals, err := queryValues(raw)
		if err != nil {
			return fmt.Errorf("query %s: %w", name, err)
		}
		q[name] = vals
	}
	u.RawQuery = q.Encode()
	req, err := http.NewRequest(strings.ToUpper(ex.Method), u.String(), nil)
	if err != nil {
		return err
	}
	req.Header.Set("X-Replay-Exchange", strconv.Itoa(ex.Index))
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.Header.Get("X-Replay-Miss") != "" {
		body, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("the replay server had no match: %s", strings.TrimSpace(string(body)))
	}
	parsed, err := parse(resp)
	if err != nil {
		return err
	}
	return checkDecoded(parsed, resp, ex.BodyKind)
}

// What replay_go.json says of an operation that didn't fail. When its exchanges differ, the one
// listed last here wins.
const (
	notReplayable = "not replayable"
	rawBody       = "raw body only" // an event stream: the generated client has no type for its events
	decodedOK     = "ok"
)

var rank = map[string]int{"": 0, notReplayable: 1, rawBody: 2, decodedOK: 3}

func main() {
	base := flag.String("base", "http://127.0.0.1:8787", "the replay server, without /v1")
	out := flag.String("out", "", "write the per-operation results here as JSON")
	expect := flag.Int("expect", -1, "fail unless exactly this many operations decode")
	spec := flag.String("check-spec", "", "only check that every operation in this spec has a parse function")
	flag.Parse()
	if *spec != "" {
		n, err := checkSpec(*spec)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Printf("all %d operations have a parse function\n", n)
		return
	}
	*base = strings.TrimRight(*base, "/")
	client := &http.Client{}

	var index []exchange
	if err := getJSON(client, *base+"/__replay/exchanges", &index); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}

	// Keyed like replay_python.json, so check.py can read both. The first failure per operation is
	// kept, but its later exchanges are still replayed, so their misses show up.
	results := map[string]string{}
	replayed := 0
	for _, ex := range index {
		if ex.Template == "" {
			continue
		}
		result := notReplayable
		if ex.Replayable {
			parse, ok := render.Parsers[goName(ex.OperationID)]
			if !ok {
				result = "no parse function"
			} else {
				replayed++
				if err := replay(client, *base, ex, parse); err != nil {
					result = fmt.Sprintf("exchange %d: %v", ex.Index, err)
				} else if ex.BodyKind == "events" {
					result = rawBody
				} else {
					result = decodedOK
				}
			}
		}
		key := strings.ToUpper(ex.Method) + " " + ex.Template
		old, oldFine := rank[results[key]]
		if now, fine := rank[result]; oldFine && (!fine || now > old) {
			results[key] = result
		}
	}

	var misses []json.RawMessage
	if err := getJSON(client, *base+"/__replay/misses", &misses); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}

	if *out != "" {
		b, _ := json.MarshalIndent(results, "", "  ")
		if err := os.WriteFile(*out, append(b, '\n'), 0o644); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}

	keys := make([]string, 0, len(results))
	decoded, raw, skipped := 0, 0, 0
	for k, v := range results {
		switch v {
		case decodedOK:
			decoded++
		case rawBody:
			raw++
		case notReplayable:
			skipped++
		default:
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	fmt.Printf("%d exchanges replayed, %d operations: %d decoded, %d failed, %d raw body only, %d not replayable\n",
		replayed, len(results), decoded, len(keys), raw, skipped)
	for _, k := range keys {
		fmt.Printf("  %s: %s\n", k, results[k])
	}
	for _, m := range misses {
		fmt.Printf("  miss: %s\n", m)
	}
	if len(keys) > 0 || len(misses) > 0 || (*expect >= 0 && decoded != *expect) {
		if *expect >= 0 && decoded != *expect {
			fmt.Printf("expected %d operations to decode, got %d\n", *expect, decoded)
		}
		os.Exit(1)
	}
}
