idf_component_register(SRCS "main.c" "huawei.c" "modbus_tcp.c"
                       INCLUDE_DIRS "."
                       REQUIRES esp_wifi esp_netif esp_event esp_timer nvs_flash lwip
                                esp_http_server esp_driver_usb_serial_jtag esp_app_format)
