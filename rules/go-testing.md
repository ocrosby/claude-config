---
description: Go test conventions: stdlib `testing`, `_test` package suffix for black-box tests, table-driven tests with `t.Run`, `t.Helper()` in helpers, `t.Cleanup()` for teardown, `httptest` for HTTP, fakes over mocks, race detector on, every run bounded by a timeout. Fires on `**/*_test.go`.
paths:
  - "**/*_test.go"
  - "**/testdata/**"
---

# Go Testing

For the behavior-vs-implementation stance that governs *what* to test, see `rules/black-box-testing.md` — the `_test` package suffix below is the mechanical form of that preference. For how to grade the assertions once tests exist, see `rules/mutation-testing.md` (`gremlins`).

## Framework

- Use the stdlib `testing` package — no external test frameworks
- Use `testify/assert` and `testify/require` for assertions if the project already uses them
- Use `httptest` for HTTP handler testing

## Structure

- Test files live next to the code they test: `user.go` → `user_test.go`
- Use `_test` package suffix for black-box tests: `package user_test`
- Use the same package for white-box tests when testing unexported functions
- `testdata/` directories for test fixtures (automatically ignored by `go build`)

## Writing Tests

### Arrange / Act / Assert

Structure every test with three labeled comment sections:

```go
func TestCreateUser_DuplicateEmail(t *testing.T) {
    // Arrange
    repo := &fakeRepo{users: map[string]*User{}}
    svc := NewUserService(repo)
    _ = svc.Create(context.Background(), "Alice", "a@b.com")

    // Act
    _, err := svc.Create(context.Background(), "Bob", "a@b.com")

    // Assert
    if !errors.Is(err, ErrDuplicateEmail) {
        t.Errorf("got %v, want ErrDuplicateEmail", err)
    }
}
```

- Always include all three `// Arrange`, `// Act`, and `// Assert` comments even when a section is short
- Keep each section visually distinct — a blank line before each comment
- In table-driven tests, put AAA comments inside the `t.Run` subtest body

### Table-driven tests

```go
func TestCreateUser(t *testing.T) {
    tests := []struct {
        name    string
        input   string
        want    string
        wantErr bool
    }{
        {name: "valid email", input: "a@b.com", want: "a@b.com"},
        {name: "empty email", input: "", wantErr: true},
    }

    for _, tt := range tests {
        t.Run(tt.name, func(t *testing.T) {
            got, err := CreateUser(tt.input)
            if tt.wantErr {
                if err == nil {
                    t.Fatal("expected error, got nil")
                }
                return
            }
            if err != nil {
                t.Fatalf("unexpected error: %v", err)
            }
            if got.Email != tt.want {
                t.Errorf("got %q, want %q", got.Email, tt.want)
            }
        })
    }
}
```

### Test helpers

```go
func newTestUser(t *testing.T) *User {
    t.Helper()
    return &User{ID: "test-id", Name: "Test User", Email: "test@example.com"}
}
```

- Always call `t.Helper()` in test helper functions
- Use `t.Cleanup()` for teardown instead of `defer` when the cleanup is test-scoped
- Use `t.TempDir()` for temporary directories

### Interface-based testing

```go
type fakeRepo struct {
    users map[string]*User
}

func (r *fakeRepo) FindByID(ctx context.Context, id string) (*User, error) {
    u, ok := r.users[id]
    if !ok {
        return nil, ErrNotFound
    }
    return u, nil
}
```

- Define fakes that implement port interfaces — prefer fakes over mocking libraries
- Fakes live in the test file or a shared `testutil` package

## HTTP Handler Testing

```go
func TestGetUser(t *testing.T) {
    handler := NewHandler(&fakeRepo{users: map[string]*User{"1": {ID: "1", Name: "Alice"}}})
    srv := httptest.NewServer(handler)
    defer srv.Close()

    resp, err := http.Get(srv.URL + "/users/1")
    if err != nil {
        t.Fatalf("request failed: %v", err)
    }
    defer resp.Body.Close()

    if resp.StatusCode != http.StatusOK {
        t.Errorf("got status %d, want %d", resp.StatusCode, http.StatusOK)
    }
}
```

## Running Tests

```bash
go test ./...                    # all tests
go test ./internal/domain/...    # specific package
go test -race ./...              # with race detector
go test -count=1 ./...           # no caching
go test -cover ./...             # with coverage
```

### Bound every run

A hang should fail in seconds, not stall the session. Treat these as mandatory whenever the code under test loops, searches, schedules, retries, or waits — and always for exploratory runs (mutants, probes, repros), which are the runs most likely to hang.

- **`go test`**: pass `-timeout` (e.g. `go test -timeout 60s ./...`). The default is 10 minutes, so a hung test burns 10 minutes before reporting anything.
- **`go run` probes and other long-running commands**: there is no timeout flag, and macOS has no `timeout(1)`. Wrap the command: `~/.claude/scripts/with-timeout.sh 60 go run ./probe`. It kills the command's whole process group and exits 124 on timeout. Do not use `perl -e 'alarm N; exec @ARGV'`: Go programs ignore SIGALRM, and `go run` starts the binary as a child process, so a hung probe keeps running.
- **Inside a test**: when the call under test could loop forever (a search, a scheduler's `Next`, a retry loop, a daemon that should have returned an error), run it in a goroutine and `select` on `time.After(limit)`, so a regression fails with `t.Fatalf` instead of blocking. Pair it with `t.Cleanup` that stops any background work a failed test leaves running.

**Why:** 2026-12-14 (astromech), two unbounded runs hung for about 5 minutes each before being killed: a mutant that turned an error path into a blocking daemon, and a DST probe of a `Next` that looped forever. Both were real bugs a bounded run would have reported in seconds.

## Anti-Patterns

- External test frameworks (`gocheck`, `ginkgo`) when stdlib suffices
- Not using `t.Run` for subtests — makes failures hard to identify
- Not using `t.Helper()` — error locations point to the helper, not the caller
- Mocking libraries when a simple fake implements the interface
- Tests that depend on execution order or shared mutable state
- Ignoring the race detector (`-race`)
- Running `go test` or a `go run` probe without a timeout — see *Bound every run*
