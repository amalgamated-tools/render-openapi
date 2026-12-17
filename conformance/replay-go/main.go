// Command replay-go feeds every replayable exchange that conformance/replay_server.py serves to the
// Go client that oapi-codegen generates from openapi.json, and reports which operations' recorded
// responses the client can't decode. It's the Go counterpart of replay_python.py, except that the
// responses come over HTTP from the replay server, so the generated package is used only through
// its exported Parse<Operation>Response functions.
//
// Usage: replay-go [-base http://127.0.0.1:8787] [-out replay_go.json] [-expect N]
//
// It exits 1 if a response fails to decode, a request misses the recording, or (with -expect) the
// number of operations decoded isn't N.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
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
	return parse(resp)
}

func main() {
	base := flag.String("base", "http://127.0.0.1:8787", "the replay server, without /v1")
	out := flag.String("out", "", "write the per-operation results here as JSON")
	expect := flag.Int("expect", -1, "fail unless exactly this many operations decode")
	flag.Parse()
	*base = strings.TrimRight(*base, "/")
	client := &http.Client{}

	var index []exchange
	if err := getJSON(client, *base+"/__replay/exchanges", &index); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}

	// Keyed like replay_python.json, so check.py can read both. The first failure per operation is kept.
	results := map[string]string{}
	for _, ex := range index {
		if ex.Template == "" {
			continue
		}
		key := strings.ToUpper(ex.Method) + " " + ex.Template
		if r, seen := results[key]; seen && r != "ok" && r != "not replayable" {
			continue
		}
		if !ex.Replayable {
			if _, seen := results[key]; !seen {
				results[key] = "not replayable"
			}
			continue
		}
		parse, ok := render.Parsers[goName(ex.OperationID)]
		if !ok {
			results[key] = "no parse function"
			continue
		}
		if err := replay(client, *base, ex, parse); err != nil {
			results[key] = fmt.Sprintf("exchange %d: %v", ex.Index, err)
			continue
		}
		results[key] = "ok"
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
	decoded, skipped := 0, 0
	for k, v := range results {
		switch v {
		case "ok":
			decoded++
		case "not replayable":
			skipped++
		default:
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	fmt.Printf("%d operations: %d decoded, %d failed, %d not replayable\n",
		len(results), decoded, len(keys), skipped)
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
