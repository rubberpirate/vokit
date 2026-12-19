package vivo

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestNegotiateAutoConnectAndPhoneIdentity(t *testing.T) {
	var versionBody, baseBody map[string]any
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("invalid request body")
		}
		switch r.URL.Path {
		case "/version":
			versionBody = body
			fmt.Fprint(w, `{"code":"0000","data":{"pcSuiteVersionCode":70007,"connBaseVersionCode":3134,"enpVer":1}}`)
		case "/base-info":
			baseBody = body
			fmt.Fprint(w, `{"code":"0000","data":{"mobileDeviceId":"phone-device-id","phoneBleId":"phone-ble-id","mobileDeviceName":"Phone"}}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	client, err := newPhoneClientTrust(server.URL, "", true)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	s := &Session{Identity: Identity{DeviceID: "pc-id"}, HostName: "PC", Token: "saved-token", AutoConnect: true}
	if _, err := client.Negotiate(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	if versionBody["isAutoConnect"] != true || baseBody["isAutoConnect"] != true {
		t.Fatal("auto-connect flag was not sent while resuming")
	}
	if s.PhoneDeviceID != "phone-device-id" || s.PhoneBleID != "phone-ble-id" || s.DeviceName != "Phone" {
		t.Fatalf("phone identity missing: %q %q %q", s.PhoneDeviceID, s.PhoneBleID, s.DeviceName)
	}
}

func TestNegotiateAuthorizationFailureIsPairable(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden, 445} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(status)
			}))
			defer server.Close()
			client, err := newPhoneClientTrust(server.URL, "", true)
			if err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			_, err = client.Negotiate(context.Background(), &Session{Token: "secret"})
			if !errors.Is(err, ErrPhoneAuthorization) || !NeedsPairing(err) || strings.Contains(err.Error(), "secret") {
				t.Fatalf("authorization failure not classified safely: %v", err)
			}
		})
	}
}
