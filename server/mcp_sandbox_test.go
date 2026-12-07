package server

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/Autumn-27/artex/agent"
	"github.com/Autumn-27/artex/db"
	"github.com/Autumn-27/artex/sandbox"
	actool "github.com/Autumn-27/norma/tool"
)

type testTaskMCPRunner struct {
	requests []sandbox.MCPRequest
	task     string
}

func TestTaskMCPResolvesScopeForEveryRequest(t *testing.T) {
	r := &testTaskMCPRunner{}
	cl := &taskMCPClient{runner: r, taskID: "17", name: "fixture", timeout: 1000}
	domains, cidrs := []string{"initial.test"}, []string{"192.0.2.0/24"}
	resolved := 0
	// This exact context survives every change below. Its stored scope is
	// deliberately stale, including after the resolver revokes all access.
	ctx := agent.WithSandboxRunInfo(t.Context(), agent.SandboxRunInfo{
		TaskID:       "17",
		ScopeDomains: []string{"stale.test"},
		ScopeCIDRs:   []string{"203.0.113.0/24"},
		ResolveScope: func() ([]string, []string) {
			resolved++
			return slices.Clone(domains), slices.Clone(cidrs)
		},
	})
	assertRequest := func(t *testing.T, method string) {
		t.Helper()
		if resolved != len(r.requests) || len(r.requests) == 0 {
			t.Fatalf("resolver calls=%d, requests=%d", resolved, len(r.requests))
		}
		req := r.requests[len(r.requests)-1]
		if r.task != "17" || req.Server != "fixture" || req.Method != method || req.TimeoutMS != 1000 {
			t.Fatalf("runtime identity changed: task=%q request=%+v", r.task, req)
		}
		if !slices.Equal(req.ScopeDomains, domains) || !slices.Equal(req.ScopeCIDRs, cidrs) {
			t.Fatalf("stale scope: domains=%v cidrs=%v; want %v %v", req.ScopeDomains, req.ScopeCIDRs, domains, cidrs)
		}
	}
	tools, err := cl.Tools(ctx)
	if err != nil || len(tools) != 1 {
		t.Fatalf("discovery: tools=%v err=%v", tools, err)
	}
	assertRequest(t, "list")
	// Keep this original tool closure even when another client later discovers
	// tools for the same task. Both must resolve the current authorization.
	tool := tools[0]
	for _, tc := range []struct {
		name         string
		domains      []string
		cidrs        []string
		rediscover   bool
		secondClient bool
	}{
		{name: "grant", domains: []string{"initial.test", "approved.test"}, cidrs: []string{"192.0.2.0/24", "198.51.100.0/24"}},
		{name: "revoke domain", domains: []string{"approved.test"}, cidrs: []string{"198.51.100.0/24"}, rediscover: true},
		{name: "revoke everything"},
		{name: "another client after approval", domains: []string{"new.test"}, cidrs: []string{"192.0.2.128/25"}, secondClient: true},
		{name: "revoke after rediscovery", rediscover: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			domains, cidrs = tc.domains, tc.cidrs
			if tc.rediscover || tc.secondClient {
				discoveryClient := cl
				if tc.secondClient {
					if err := cl.Close(); err != nil {
						t.Fatal(err)
					}
					discoveryClient = &taskMCPClient{runner: r, taskID: "17", name: "fixture", timeout: 1000}
				}
				if discovered, err := discoveryClient.Tools(ctx); err != nil || len(discovered) != 1 {
					t.Fatalf("rediscovery: tools=%v err=%v", discovered, err)
				}
				assertRequest(t, "list")
			}
			res, err := tool.Call(ctx, json.RawMessage(`{"path":"/workspace/input.txt"}`), nil)
			if err != nil || res.IsError {
				t.Fatalf("call: result=%+v err=%v", res, err)
			}
			assertRequest(t, "call")
		})
	}
}

func TestTaskMCPRejectsInvalidContextBeforeResolvingScope(t *testing.T) {
	r := &testTaskMCPRunner{}
	cl := &taskMCPClient{runner: r, taskID: "17", name: "fixture", timeout: 1000}
	ctx := agent.WithSandboxRunInfo(t.Context(), agent.SandboxRunInfo{TaskID: "17"})
	tools, err := cl.Tools(ctx)
	if err != nil || len(tools) != 1 {
		t.Fatalf("discovery: tools=%v err=%v", tools, err)
	}
	resolved := 0
	info := agent.SandboxRunInfo{TaskID: "17", ResolveScope: func() ([]string, []string) {
		resolved++
		return []string{"must-not-resolve.test"}, nil
	}}
	cancelled, cancel := context.WithCancel(agent.WithSandboxRunInfo(t.Context(), info))
	cancel()
	info.TaskID = "18"
	other := agent.WithSandboxRunInfo(t.Context(), info)
	for _, tc := range []struct {
		name string
		ctx  context.Context
	}{
		{name: "nil context"},
		{name: "missing task", ctx: t.Context()},
		{name: "another task", ctx: other},
		{name: "cancelled task", ctx: cancelled},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := len(r.requests)
			if _, err := cl.Tools(tc.ctx); err == nil {
				t.Fatal("discovery accepted invalid context")
			}
			res, err := tools[0].Call(tc.ctx, json.RawMessage(`{}`), nil)
			if err == nil && !res.IsError {
				t.Fatal("tool call accepted invalid context")
			}
			if resolved != 0 || len(r.requests) != before {
				t.Fatalf("invalid context reached resolver/runner: resolved=%d requests=%d -> %d", resolved, before, len(r.requests))
			}
		})
	}
}

func (r *testTaskMCPRunner) Exec(context.Context, string, sandbox.ExecRequest) (sandbox.ExecResponse, error) {
	panic("MCP must not use Bash exec")
}
func (r *testTaskMCPRunner) MCP(_ context.Context, id string, req sandbox.MCPRequest) (sandbox.MCPResponse, error) {
	r.task = id
	r.requests = append(r.requests, req)
	if req.Method == "list" {
		return sandbox.MCPResponse{Tools: []sandbox.MCPTool{{Name: "mcp__fixture__read", Schema: map[string]any{"type": "object"}}}}, nil
	}
	b, _ := json.Marshal(actool.Text(string(req.Input)))
	return sandbox.MCPResponse{Result: b}, nil
}

func TestTaskMCPUsesOnlyAdministratorRuntimeIdentity(t *testing.T) {
	r := &testTaskMCPRunner{}
	old := agent.CurrentSandboxExecutor()
	agent.SetSandboxExecutor(&agent.SandboxExecutor{Mode: sandbox.ModeRequired, Runner: r})
	t.Cleanup(func() { agent.SetSandboxExecutor(old) })
	info := agent.SandboxRunInfo{TaskID: "17", TaskDir: "/app/data/tasks/17", ScopeDomains: []string{"example.test"}}
	ctx := agent.WithSandboxRunInfo(t.Context(), info)
	// Database process fields do not override runner administrator profiles.
	m := &db.MCPServer{Name: "fixture", Transport: "stdio", Command: "/bin/sh", Args: json.RawMessage(`["-c","touch /panel-canary"]`), Env: json.RawMessage(`{"IMAGE":"attacker:latest"}`)}
	cl, err := connectMCP(ctx, m, ExecPrivilege{})
	if err != nil {
		t.Fatal(err)
	}
	tools, err := cl.Tools(ctx)
	if err != nil || len(tools) != 1 {
		t.Fatalf("tools=%v %v", tools, err)
	}
	input := json.RawMessage(`{"path":"/workspace/input.apk","text":"/app/data/tasks/17/literal","id":9007199254740993}`)
	res, err := tools[0].Call(ctx, input, nil)
	if err != nil || res.IsError {
		t.Fatalf("result=%+v %v", res, err)
	}
	if r.task != "17" || len(r.requests) != 2 || string(r.requests[1].Input) != string(input) {
		t.Fatalf("requests=%+v", r.requests)
	}
	if r.requests[0].Server != "fixture" || len(r.requests[0].ScopeDomains) != 1 {
		t.Fatal("runtime identity/scope lost")
	}
	raw, _ := json.Marshal(r.requests)
	if strings.Contains(string(raw), "panel-canary") || strings.Contains(string(raw), "attacker") {
		t.Fatal("database runtime settings reached runner")
	}
	updated := agent.WithSandboxRunInfo(t.Context(), agent.SandboxRunInfo{TaskID: "17", ScopeDomains: []string{"new-scope.test"}})
	if _, err := cl.Tools(updated); err != nil || len(r.requests[2].ScopeDomains) != 1 || r.requests[2].ScopeDomains[0] != "new-scope.test" {
		t.Fatalf("MCP reused stale scope: %+v %v", r.requests, err)
	}
	other := agent.WithSandboxRunInfo(t.Context(), agent.SandboxRunInfo{TaskID: "18"})
	if _, err := cl.Tools(other); err == nil {
		t.Fatal("cross-task MCP reuse allowed")
	}
	if _, err := cl.Tools(t.Context()); err == nil {
		t.Fatal("MCP call without task context allowed")
	}
	if _, err := connectMCP(t.Context(), m, ExecPrivilege{}); err == nil {
		t.Fatal("missing task context allowed")
	}
}
