package vivo

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRegionQRAndHandshake(t *testing.T) {
	s, err := NewSession(Identity{DeviceID: "fixture-pc"}, "Fixture PC", "192.168.1.8")
	if err != nil {
		t.Fatal(err)
	}
	s.SID = "fixture-sid"
	overseas, err := s.QR(RegionOverseas.Gateway())
	if err != nil || !strings.HasPrefix(overseas, "pcsuite:in-psuite.vivo.com/vbusiness?") {
		t.Fatal("overseas QR handler", overseas, err)
	}
	s.Region = RegionChina
	china, err := s.QR(RegionChina.Gateway())
	if err != nil || !strings.HasPrefix(china, "https://psuite.vivo.com.cn/vbusiness?") {
		t.Fatal("China QR handler", china, err)
	}
	for _, value := range []string{"", "unknown"} {
		if _, err := ParseRegion(value); err == nil {
			t.Fatal("accepted invalid region", value)
		}
	}
	for _, region := range []Region{RegionChina, RegionOverseas} {
		t.Run(string(region), func(t *testing.T) {
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if json.NewDecoder(r.Body).Decode(&body) != nil {
					t.Error("invalid request")
				}
				switch r.URL.Path {
				case "/version":
					if body["isOversea"] != region.Overseas() {
						t.Error("wrong regional handshake flag")
					}
					fmt.Fprint(w, `{"code":"0000","data":{"pcSuiteVersionCode":70007,"connBaseVersionCode":3134,"enpVer":1}}`)
				case "/base-info":
					ble := "fixture-pc"
					if region == RegionChina {
						ble = ""
					}
					if body["pcBleId"] != ble {
						t.Error("wrong regional base-info")
					}
					fmt.Fprint(w, `{"code":"0000","data":{}}`)
				default:
					t.Error("unexpected request")
				}
			}))
			defer server.Close()
			client, err := newPhoneClientTrust(server.URL, "", true)
			if err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			session := &Session{Region: region, Identity: Identity{DeviceID: "fixture-pc"}, Token: "fixture-token"}
			if _, err := client.Negotiate(context.Background(), session); err != nil {
				t.Fatal(err)
			}
		})
	}
}
