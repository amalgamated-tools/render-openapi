package render

import "net/http"

// SandboxPlan is the type openapi.json's `x-go-type: SandboxPlan` names for a sandbox's compute
// plan. Render's spec carries that extension for its own Go SDK, which defines the type; oapi-codegen
// doesn't, so a client generated from the spec doesn't compile without it. The schema is an open
// enum (known plans or any string), so a string is the faithful Go type.
type SandboxPlan = string

// Parser decodes one operation's response with its generated Parse<Operation>Response function, and
// returns the *<Operation>Response it gives.
type Parser func(*http.Response) (any, error)
