import json
import shutil
import usb.core
import usb.util
import usb.backend.libusb1
import libusb
import tarfile
import lz4.frame
import argparse
import struct
import sys
import os
import coloredlogs
import logging
from time import sleep
import re

EXYNOS_DATA = None

soc     = ""
logger  = logging.getLogger(__name__)
verbose = False

def write_u32(value):
    return struct.pack('<I', value)

def write_header(data, size):
    data[0:4] = b"\x1BDNW"
    data[4:8] = write_u32(size)

def load_file(file_input):
    try:
        if isinstance(file_input, str):  # If input is a filename
            with open(file_input, 'rb') as file:
                file_data = file.read()
        elif isinstance(file_input, bytes):  # If input is raw bytes
            file_data = file_input
        else:
            raise TypeError("Invalid file input type. Must be filename (str) or raw data (bytes).")

        size = len(file_data) + 10
        block = bytearray(size)
        block[8:8+len(file_data)] = file_data

        return block
    except Exception as e:
        logger.critical(f"Error loading file: {e}")
        return None

def append_checksum(data):
    data[-2:] = struct.pack('<H', 0xFFFF)

def find_device():
    usb_backend = None
    device_connection_attempts = 0

    if os.name == "nt":
        usb_backend = usb.backend.libusb1.get_backend(find_library=lambda x: libusb.dll._name)

    while True:
        device = usb.core.find(idVendor=0x04e8, idProduct=0x1234, backend=usb_backend)

        if device is None:
            if device_connection_attempts == 15:
                device_connection_attempts = 0

                print()
                logger.debug(f"Tip: Plug in your device with the power button pressed.")

            print(".", end="", flush=True)
            device_connection_attempts += 1
            sleep(1)
        else:
            print()
            return device

def print_crash_info(crash_str):
    logger.critical(f"Crash information:")
    chunks = [crash_str[i:i+8] for i in range(0, len(crash_str), 8)]

    version = chunks[1]
    soc_id = chunks[2]
    chip_id0 = chunks[3]
    chip_id1 = chunks[4]
    rst_stat = chunks[9]
    om_stat = chunks[11]
    key_bank_addr = chunks[13]
    bootdevice_information = chunks[26]
    status_reg0 = chunks[27]
    status_reg1 = chunks[28]
    
    logger.critical(f"Version: {version}")
    logger.critical(f"SoC ID: {soc_id}")
    logger.critical(f"Chip IDs: {chip_id0}, {chip_id1}")
    logger.critical(f"Reset Status: {rst_stat}")
    logger.critical(f"OM Status: {om_stat}")
    logger.critical(f"Key Bank Address: {key_bank_addr}")
    logger.critical(f"Boot Device Info: {bootdevice_information}")
    logger.critical(f"Status Registers: {status_reg0}, {status_reg1}")


def claim_device(device):
    if os.name != "nt":
        try:
            if device.is_kernel_driver_active(0):
                device.detach_kernel_driver(0)
        except usb.core.USBError:
            pass

    usb.util.claim_interface(device, 0)

def reconnect_device(old_device):
    old_addr = getattr(old_device, "address", None)
    try:
        usb.util.dispose_resources(old_device)
    except Exception:
        pass

    logger.warning("USB re-enumeration detected, waiting for device...")
    usb_backend = None
    if os.name == "nt":
        usb_backend = usb.backend.libusb1.get_backend(find_library=lambda x: libusb.dll._name)

    for _ in range(30):
        dev = usb.core.find(idVendor=0x04e8, idProduct=0x1234, backend=usb_backend)
        if dev is None or (old_addr is not None and dev.address != old_addr):
            break
        sleep(0.1)

    new_device = find_device()
    claim_device(new_device)
    logger.warning("Reconnected to device.")
    return new_device

def send_part_to_device(device, file, filename):
    file_size = len(file)

    logger.warning(f"=> Uploading {file_size} bytes")

    write_header(file, file_size)
    append_checksum(file)

    try:
        ret = device.write(2, file, timeout=50000)
    except usb.core.USBError as e:
        logger.warning(f"USB write interrupted ({e}), attempting reconnect...")
        device = reconnect_device(device)
        ret = device.write(2, file, timeout=50000)

    if EXYNOS_DATA["response_support"] == True and verbose == True:
        while True:
            try:
                data = device.read(0x81, 512, timeout=50)

                byte_str = ''.join(chr(n) for n in data[0:])
                response = byte_str.split('\x00',1)[0]

                if len(response) != 0:
                    if not "UUUUUUUU" in response:
                        logger.debug(f"=> Device Response: {response}")
                    else:
                        logger.critical("BootROM Crash Detected")
                        tmp = response

                        try:
                            data = device.read(0x81, 512, timeout=50)

                            byte_str = ''.join(chr(n) for n in data[0:])
                            response = byte_str.split('\x00',1)[0]

                            if len(response) != 0:
                                tmp = f"{tmp}{response}"
                        except:
                            break

                        tmp = tmp[2:]
                        print_crash_info(tmp)
            except:
                break

    if ret == file_size:
        logger.info(f"=> {ret} bytes written.")
    else:
        logger.critical(f"=> {ret} bytes written.")
        logger.critical(f"Failed to write {file_size} bytes")
        sys.exit(-1)

    print()
    return device

def extract_bl_tar(path):
    output_dir = "./output/"

    os.makedirs (output_dir, exist_ok=True)

    with tarfile.open(path, 'r') as tar:
        members = tar.getmembers()

        try:
            tar.extractall(path=output_dir, members=members, filter="data")
        except:
            logger.critical("Failure in extracting BL tar! Bailing!")
            sys.exit(-1)

        for resultant_bin in members:
            resultant_bin_path = os.path.join(output_dir, resultant_bin.name)

            with open(resultant_bin_path, 'rb') as input_lz4:
                try:
                    filename_no_lz4 = os.path.splitext(resultant_bin_path)[0]

                    with open(filename_no_lz4, 'wb') as output_bin:
                        output_bin.write(lz4.frame.decompress(input_lz4.read()))

                        output_bin.close()

                    logger.warning(f"Extracted: {resultant_bin.name}")
                except:
                    logger.critical("Failure in extracting LZ4 archives! Bailing!")
                    sys.exit(-1)

    print()

def delete_file(filename):
    try:
        os.remove(filename)
        logger.warning(f"Deleted: {filename}")
    except:
        pass

def legacy_soc_detection():
    with open("output/sboot.bin", "rb") as sboot:
        sboot_data = sboot.read()
        soc_pattern = re.compile(b'EXYNOS[0-9]+')
        matches = soc_pattern.findall(sboot_data)

        if not matches:
            logger.critical("Failed to detect SoC from sboot.bin!")
            sys.exit(-1)

        return f"{matches[0].decode('utf-8').title()}"

def resolve_split_length(sboot, start, length):
    if length != "auto":
        return length

    sboot.seek(start)
    remaining = sboot.read()
    marker = b"VERSION_-+L0\x00\x00\x00\x00"
    marker_offset = remaining.rfind(marker)

    if marker_offset == -1:
        raise ValueError("Failed to auto-detect bootloader split length from sboot.bin!")

    detected_length = marker_offset + 0x120
    if detected_length > len(remaining):
        raise ValueError("Auto-detected bootloader split length exceeds sboot.bin size!")

    return detected_length

def display_and_verify_device_info(device):
    global EXYNOS_DATA

    device_config = device.get_active_configuration()

    soc = usb.util.get_string(device, device.iProduct).strip("\0")
    usb_serial_num = usb.util.get_string(device, device.iSerialNumber)
    usb_booting_version = usb.util.get_string(device, device_config[(0, 0)].iInterface)

    print()
    logger.debug(f"==================== Device Information ====================")
    logger.info(f"SoC: {soc}".center(60))

    # Extremely old SoCs don’t host this information
    if usb_serial_num != None:
        logger.info(f"SoC ID: {usb_serial_num[0:15]}".center(60))
        logger.info(f"Chip ID: {usb_serial_num[15:31]}".center(60))

    if usb_booting_version != None:
        logger.info(f"USB Booting Version: {usb_booting_version[12:16]}".center(60))

    print()

    if soc == "SEC S5PC210 Test B/D":
        logger.error("Legacy SoC detected, attempting to detect SoC via S-Boot image.")
        soc = legacy_soc_detection()
        logger.error(f"Detected SoC: {soc}")

    try:
        with open (f"ExynosData/{soc}.json", "r") as f:
            EXYNOS_DATA = json.load (f)
    except:
        logger.critical("This SoC is not Supported!")
        sys.exit(-1)

def main():
    global verbose

    coloredlogs.install(
        level="DEBUG",
        fmt="%(asctime)s %(message)s",
        level_styles={
            'debug': {'color': 'magenta'},
            'info': {'color': 'green'},
            'warning': {'color': 'white', 'bold': True},
            'error': {'color': 'yellow', 'bold': True},
            'critical': {'color': 'red', 'bold': True},
        },
        field_styles={
            'asctime': {'color': 'blue'},
            'levelname': {'bold': True},
        }
    )

    logger.debug(r"""
  _    _ _    _ ____  ____  _      ______
 | |  | | |  | |  _ \|  _ \| |    |  ____|
 | |__| | |  | | |_) | |_) | |    | |__
 |  __  | |  | |  _ <|  _ <| |    |  __|
 | |  | | |__| | |_) | |_) | |____| |____
 |_|  |_|\____/|____/|____/|______|______|
    """)

    print("USB Recovery Tool")
    print("Version 1.0 (c) 2025 Umer Uddin <umer.uddin@mentallysanemainliners.org>")
    print()
    logger.error("Notice: This program and it's source code is licensed under GPL 2.0.")
    logger.error("Notice: If you have paid for this, you have been scammed!")
    logger.error("Please issue a refund and get the official program from")
    logger.info("https://github.com/halal-beef/hubble")
    print()

    parser = argparse.ArgumentParser(description="USB Recovery Tool for Exynos devices.")
    parser.add_argument('-b', '--bl-tar', type=str, help="Path to the .tar or .tar.md5 file", required=True)
    parser.add_argument('-v', '--verbose', action="store_true", help="Enables more Logs during Operation")

    args = parser.parse_args()

    if args.bl_tar:
        if os.path.isfile(args.bl_tar):
            logger.warning(f"Using file: {args.bl_tar}")
        else:
            logger.critical(f"Error: The file {args.bl_tar} does not exist or is not a valid file.")
            sys.exit(-1)

    if args.verbose:
        verbose = True

    logger.warning("Extracting files...")
    extract_bl_tar(args.bl_tar)

    logger.warning("Waiting for device")
    device = find_device()
    logger.warning("Found device.")

    display_and_verify_device_info(device)

    logger.warning(f"Starting USB booting...")
    print()

    claim_device(device)

    with open("output/sboot.bin", "rb") as sboot:
        for img_name, split_params in EXYNOS_DATA["bootloader_splits"].items():
            try:
                if split_params.get("reconnect", False):
                    device = reconnect_device(device)

                start = split_params["start"]
                length = resolve_split_length(sboot, start, split_params["length"])
                logger.debug(f"Sending file part {img_name} (0x{start:X} - 0x{start + length:X})...")

                sboot.seek(start)
                sboot_section = load_file(sboot.read(length))

                if sboot_section is None:
                    logger.critical(f"Failed to load {img_name}")
                    sys.exit(-1)

                device = send_part_to_device(device, sboot_section, img_name)
            except Exception as e:
                logger.critical(f"Error when trying to process sboot.bin! ({e})")
                sys.exit(-1)

        sboot.close()

    for file_to_send in EXYNOS_DATA["files_to_send"]:
        logger.debug(f"Uploading file {file_to_send}...")

        file_data = load_file(f"output/{file_to_send}")

        if file_data is None:
            logger.critical(f"Failed to load {file_to_send}")
            sys.exit(-1)

        try:
            device = send_part_to_device(device, file_data, file_to_send)
        except:
            pass

    usb.util.release_interface(device, 0)
    usb.util.dispose_resources(device)

    logger.warning("Cleaning up...")
    print()

    shutil.rmtree ("./output")

    print()
    logger.error("You should be in download mode now, please reflash the stock firmware as the bootloader will still be wiped.")

if __name__ == "__main__":
    main()
