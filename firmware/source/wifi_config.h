// Fallback WiFi credentials.
//
// Runtime WiFi settings are normally sent by sms_listener.py with the UART
// {"type":"wifi","ssid":"...","password":"..."} command and persisted in ESP32 NVS.
// Keep these placeholders for first boot or offline firmware testing.
#pragma once

#define WIFI_SSID "YOUR_WIFI_SSID"
#define WIFI_PASS "YOUR_WIFI_PASSWORD"
