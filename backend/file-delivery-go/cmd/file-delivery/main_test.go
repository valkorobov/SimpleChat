package main

import (
	"strings"
	"testing"
)

func TestInvalidConfigFailsWithoutSecrets(t *testing.T) {
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
	t.Setenv("SIMPLECHAT_WEB_ORIGIN", "https://example.test/unexpected")
	t.Setenv("SIMPLECHAT_FILES_IDENTITY_RPC_KEY", "secret")
	t.Setenv("SIMPLECHAT_FILES_RPC_KEY", "secret")
	t.Setenv("SIMPLECHAT_S3_SECRET_KEY", "secret")
	t.Setenv("SIMPLECHAT_S3_ENDPOINT", "")
	for _, field := range []string{"WEB_ORIGIN", "RPC", "storage"} {
		err := run(t.Context())
		if err == nil || !strings.Contains(err.Error(), field) || strings.Contains(err.Error(), "secret") {
			t.Fatalf("expected sanitized %s error", field)
		}
		switch field {
		case "WEB_ORIGIN":
			t.Setenv("SIMPLECHAT_WEB_ORIGIN", "https://example.test")
		case "RPC":
			t.Setenv("SIMPLECHAT_FILES_IDENTITY_RPC_KEY", strings.Repeat("x", 32))
			t.Setenv("SIMPLECHAT_FILES_RPC_KEY", strings.Repeat("y", 32))
		}
	}
}
