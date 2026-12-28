package upstream

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/smithy-go/logging"

	"simplechat/file-delivery/internal/delivery"
)

type Store struct {
	bucket  string
	objects *s3.Client
	client  *http.Client
}

// Bound a stalled S3 read without imposing a total transfer time on a slow client.
type storageConn struct{ net.Conn }

func (c storageConn) Read(p []byte) (int, error) {
	if err := c.SetReadDeadline(time.Now().Add(time.Minute)); err != nil {
		return 0, err
	}
	return c.Conn.Read(p)
}

func dialStorage(ctx context.Context, network, address string) (net.Conn, error) {
	dialer := net.Dialer{Timeout: 5 * time.Second}
	conn, err := dialer.DialContext(ctx, network, address)
	if err != nil {
		return nil, err
	}
	return storageConn{conn}, nil
}

func NewStore(endpoint, bucket, accessKey, secretKey string) (*Store, error) {
	if !validOrigin(endpoint) || bucket == "" || accessKey == "" || secretKey == "" {
		return nil, errors.New("invalid object storage configuration")
	}
	client := &http.Client{
		Transport: &http.Transport{
			DialContext:           dialStorage,
			TLSHandshakeTimeout:   5 * time.Second,
			ResponseHeaderTimeout: time.Minute,
			MaxIdleConnsPerHost:   16,
			IdleConnTimeout:       30 * time.Second,
			DisableCompression:    true,
		},
		CheckRedirect: noRedirect,
	}
	objects := s3.New(s3.Options{
		BaseEndpoint:               aws.String(strings.TrimSuffix(endpoint, "/")),
		Credentials:                credentials.NewStaticCredentialsProvider(accessKey, secretKey, ""),
		Region:                     "us-east-1",
		UsePathStyle:               true,
		HTTPClient:                 client,
		RetryMaxAttempts:           3,
		Logger:                     logging.Nop{},
		ResponseChecksumValidation: aws.ResponseChecksumValidationWhenRequired,
	})
	return &Store{bucket: bucket, objects: objects, client: client}, nil
}

func (s *Store) Close() { s.client.CloseIdleConnections() }

func (s *Store) Open(ctx context.Context, key string, interval *delivery.ByteRange) (delivery.Stream, error) {
	input := &s3.GetObjectInput{Bucket: &s.bucket, Key: &key}
	if interval != nil {
		input.Range = aws.String(fmt.Sprintf("bytes=%d-%d", interval.Start, interval.End))
	}
	item, err := s.objects.GetObject(ctx, input)
	if err != nil {
		// SDK errors may include a URL containing a private object key.
		return delivery.Stream{}, unavailable("storage_unavailable")
	}
	size := aws.ToInt64(item.ContentLength)
	if size <= 0 || !matchesRange(aws.ToString(item.ContentRange), size, interval) {
		item.Body.Close()
		return delivery.Stream{}, unavailable("storage_unavailable")
	}
	return delivery.Stream{Body: item.Body, Length: size}, nil
}

func matchesRange(header string, size int64, interval *delivery.ByteRange) bool {
	if interval == nil {
		return header == ""
	}
	expected := fmt.Sprintf("bytes %d-%d/%d", interval.Start, interval.End, interval.Total)
	return header == expected && size == interval.End-interval.Start+1
}
