package worker

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/aws-sdk-go-v2/service/s3/types"
	"github.com/aws/smithy-go/logging"
	"simplechat/media/internal/formats"
)

type storage struct {
	bucket      string
	objects     *s3.Client
	initialized bool // used by the single executor only
}

func newStorage(endpoint, bucket, access, secret string) (*storage, error) {
	u, err := url.Parse(endpoint)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || bucket == "" || access == "" || secret == "" {
		return nil, errors.New("invalid Media S3 configuration")
	}
	client := &http.Client{
		Transport: &http.Transport{
			DialContext:           (&net.Dialer{Timeout: 5 * time.Second}).DialContext,
			TLSHandshakeTimeout:   5 * time.Second,
			ResponseHeaderTimeout: time.Minute,
			IdleConnTimeout:       30 * time.Second,
			DisableCompression:    true,
		},
		Timeout:       2 * time.Minute,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	objects := s3.New(s3.Options{
		BaseEndpoint:               aws.String(strings.TrimSuffix(endpoint, "/")),
		UsePathStyle:               true,
		Region:                     "us-east-1",
		HTTPClient:                 client,
		Logger:                     logging.Nop{},
		RetryMaxAttempts:           3,
		Credentials:                credentials.NewStaticCredentialsProvider(access, secret, ""),
		RequestChecksumCalculation: aws.RequestChecksumCalculationWhenRequired,
		ResponseChecksumValidation: aws.ResponseChecksumValidationWhenRequired,
	})
	return &storage{bucket: bucket, objects: objects}, nil
}

func missing(err error) bool {
	var httpErr interface{ HTTPStatusCode() int }
	return errors.As(err, &httpErr) && httpErr.HTTPStatusCode() == http.StatusNotFound
}

func (s *storage) init(ctx context.Context) error {
	if s.initialized {
		return nil
	}
	_, err := s.objects.HeadBucket(ctx, &s3.HeadBucketInput{Bucket: &s.bucket})
	if missing(err) {
		_, err = s.objects.CreateBucket(ctx, &s3.CreateBucketInput{Bucket: &s.bucket})
		var owned *types.BucketAlreadyOwnedByYou
		if errors.As(err, &owned) {
			err = nil
		}
	}
	s.initialized = err == nil
	return err
}

// Only the upload key can be written by a client. Hash and scan a bounded,
// private snapshot, and never fetch the client-controlled key a second time.
func (s *storage) download(ctx context.Context, key, path string, size int64) (string, error) {
	r, err := s.objects.GetObject(ctx, &s3.GetObjectInput{Bucket: &s.bucket, Key: &key})
	if err != nil {
		return "", err
	}
	defer r.Body.Close()
	if r.ContentLength == nil {
		return "", errors.New("unknown object size")
	}
	if *r.ContentLength != size {
		return "", formats.Rejected("size_mismatch")
	}
	file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return "", err
	}
	hash := sha256.New()
	n, err := io.Copy(io.MultiWriter(file, hash), io.LimitReader(r.Body, size+1))
	closeErr := file.Close()
	if err != nil {
		return "", err
	}
	if closeErr != nil {
		return "", closeErr
	}
	if n < size {
		return "", io.ErrUnexpectedEOF
	}
	if n > size {
		return "", formats.Rejected("size_mismatch")
	}
	return hex.EncodeToString(hash.Sum(nil)), nil
}

func (s *storage) put(ctx context.Context, key, path, mime string) (int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return 0, err
	}
	if !info.Mode().IsRegular() || info.Size() <= 0 {
		return 0, errors.New("empty Media output")
	}
	_, err = s.objects.PutObject(ctx, &s3.PutObjectInput{Bucket: &s.bucket, Key: &key, Body: f, ContentLength: aws.Int64(info.Size()), ContentType: &mime})
	return info.Size(), err
}

func (s *storage) remove(ctx context.Context, key string) error {
	_, err := s.objects.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: &s.bucket, Key: &key})
	return err
}

func (s *storage) size(ctx context.Context, key string) (int64, error) {
	obj, err := s.objects.HeadObject(ctx, &s3.HeadObjectInput{Bucket: &s.bucket, Key: &key})
	if err != nil {
		return 0, err
	}
	if obj.ContentLength == nil {
		return 0, errors.New("unknown object size")
	}
	return *obj.ContentLength, nil
}

func (s *storage) copy(ctx context.Context, src, dst string, expected int64) error {
	n, err := s.size(ctx, src)
	if missing(err) {
		return formats.Rejected("copy_missing")
	}
	if err != nil {
		return err
	}
	if n <= 0 || (expected != 0 && n != expected) {
		return formats.Rejected("copy_missing")
	}
	_, err = s.objects.CopyObject(ctx, &s3.CopyObjectInput{Bucket: &s.bucket, Key: &dst, CopySource: aws.String(s.bucket + "/" + src)})
	if err != nil {
		return err
	}
	size, err := s.size(ctx, dst)
	if err != nil {
		return err
	}
	if size != n {
		return errors.New("copy size mismatch")
	}
	return nil
}
