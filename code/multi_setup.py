import asyncio
import json
import logging
import time
import traceback
import evdev
import multi_barcode_scan
import requests

from main import handle_args
import utilities.config_manager as config_manager

logger = logging.getLogger("multi_setup")

logging.basicConfig(level=logging.INFO)


def get_input(prompt, variant="text", options=None):
    spec = {"type": "input", "prompt": prompt, "variant": variant}
    if options is not None:
        spec["options"] = options
    print(json.dumps(spec))
    return input()


def print_output(message, variant="info"):
    print(json.dumps({"type": "output", "message": message, "variant": variant}))


def bind_all(udev_ctx):
    devices_by_path = {}

    for device_details in udev_ctx.list_devices(subsystem="input", ID_BUS="usb"):
        path = device_details.properties.get("ID_PATH")
        if not path or path in devices_by_path:
            continue

        device = multi_barcode_scan.DeviceManager.is_barcode_scanner(device_details)
        if device is not None:
            try:
                device.grab()
                devices_by_path[path] = device
            except Exception:
                try:
                    device.close()
                except Exception:
                    pass

    return devices_by_path


def release_all(devices_by_path):
    for device in devices_by_path.values():
        try:
            device.ungrab()
        except Exception:
            pass
        try:
            device.close()
        except Exception:
            pass


def fetch_location_list(conf):
    print_output("Fetching location list...", variant="info")
    url = conf.get("location_list_url", "http://identity-sds.docker.local/id/list/loc")
    retry_count = 0
    max_retries = 30
    while retry_count < max_retries:
        try:
            response = requests.get(url)
            return response.json()
        except Exception as e:
            logger.info(
                f"Unable to fetch location list from {url}: {str(e)} -- retrying (attempt {retry_count})..."
            )
            retry_count += 1
            time.sleep(5)
            if retry_count >= max_retries:
                raise e


import threading


def start_stdin_reader(loop):
    queue = asyncio.Queue()

    def _reader():
        try:
            while True:
                line = input()
                loop.call_soon_threadsafe(queue.put_nowait, line)
        except EOFError:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    return queue


async def setup_locations(location_list, old_scanner_map, all_devices_by_path):
    all_scanners_generator = multi_barcode_scan.multi_device_scan_generator(
        multi_barcode_scan.DeviceManager(all_devices_by_path)
    )

    identified_map = {}
    end_early_flag = False

    for location in location_list:
        if end_early_flag:
            break
        print_output(
            f"Please scan a barcode using the scanner for location: {location['name']}",
            variant="heading",
        )
        print_output(
            "To skip this location, type 'skip' and press Enter - or scan the 'skip' barcode.\nTo end setup, type 'end' and press Enter - or scan the 'end' barcode.",
            variant="info",
        )

        confirmed_path = None
        selected_path = None
        was_kept_from_previous = False

        # get device for location
        while True:
            reading = await all_scanners_generator.__anext__()
            device_path = reading["id"]
            barcode_content = reading["barcode"]
            if barcode_content.strip().lower() == "skip":
                print_output(
                    f"Skipping location {location['name']}",
                    variant="info",
                )
                old_path = old_scanner_map.get(location["id"])
                if old_path is not None:
                    print_output(
                        "This location had a previous scanner assigned - do you want to keep this assignment? \nType 'yes' or 'no' then press enter - or scan the appropriate barcode.",
                        variant="info",
                    )
                    while True:
                        response = await all_scanners_generator.__anext__()
                        ans = response["barcode"].strip().lower()
                        if ans in ["yes", "y", "no", "n"]:
                            break
                        print_output(
                            f"Unexpected response - received {response['barcode']}, please type 'yes' or 'no' then press enter - or scan the appropriate barcode.",
                            variant="error",
                        )
                    if ans in ["yes", "y"]:
                        if old_path not in all_devices_by_path:
                            print_output(
                                f"Previous scanner for {location['name']} is not connected - assignment not kept.",
                                variant="error",
                            )
                        elif old_path in identified_map:
                            existing_loc_name = next(
                                (
                                    loc["name"]
                                    for loc in location_list
                                    if loc["id"] == identified_map[old_path]
                                ),
                                "unknown",
                            )
                            print_output(
                                f"Cannot keep assignment - that scanner is already assigned to {existing_loc_name}.",
                                variant="error",
                            )
                        else:
                            selected_path = old_path
                            was_kept_from_previous = True
                break
            if barcode_content.strip().lower() == "end":
                print_output("Ending setup as requested", variant="info")
                end_early_flag = True
                break
            if device_path == confirmed_path:
                selected_path = device_path
                break
            else:
                if device_path in identified_map:
                    existing_loc_name = next(
                        (
                            loc["name"]
                            for loc in location_list
                            if loc["id"] == identified_map[device_path]
                        ),
                        "unknown",
                    )
                    print_output(
                        f"This scanner is already set for location {existing_loc_name}",
                        variant="error",
                    )
                    continue

                confirmed_path = device_path
                print_output(
                    f"Scanned barcode: {reading['barcode']}. Please scan again to confirm.",
                    variant="info",
                )
            continue

        # if device selected, confirm and save
        if selected_path is not None:
            msg = (
                f"Kept previous scanner for location {location['name']}"
                if was_kept_from_previous
                else f"Second scan confirmed - scanner set for location {location['name']}"
            )
            print_output(msg, variant="success")
            identified_map[selected_path] = location["id"]

    return {loc_id: path for path, loc_id in identified_map.items()}


async def setup_indexed_scanners(all_devices_by_path):
    loop = asyncio.get_running_loop()
    all_scanners_generator = multi_barcode_scan.multi_device_scan_generator(
        multi_barcode_scan.DeviceManager(all_devices_by_path)
    )

    identified_map = {}  # {device_path: index}
    total_devices = len(all_devices_by_path)
    current_index = 1

    # Single persistent stdin reader task so typed "stop" works alongside USB scanner events
    stdin_queue = start_stdin_reader(loop)
    stdin_task = asyncio.create_task(stdin_queue.get())
    scan_task = asyncio.create_task(all_scanners_generator.__anext__())

    try:
        while len(identified_map) < total_devices:
            print_output(
                f"Please scan a barcode using scanner #{current_index}",
                variant="heading",
            )
            print_output(
                "Type 'stop' and press Enter - or scan the 'stop' barcode - to finish setup.",
                variant="info",
            )

            confirmed_path = None
            selected_path = None

            while True:
                done, _ = await asyncio.wait(
                    {stdin_task, scan_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if stdin_task in done:
                    raw = stdin_task.result()
                    if raw is None:  # EOF on stdin
                        stdin_task = asyncio.create_task(asyncio.Future())  # idle
                        continue
                    typed = raw.strip().lower()
                    if typed == "stop":
                        print_output("Stopping setup as requested", variant="info")
                        return {idx: path for path, idx in identified_map.items()}
                    print_output(
                        f"Unexpected input '{typed}'. Type 'stop' and press Enter or scan a barcode.",
                        variant="error",
                    )
                    stdin_task = asyncio.create_task(stdin_queue.get())
                    continue

                if scan_task in done:
                    reading = scan_task.result()
                    scan_task = asyncio.create_task(all_scanners_generator.__anext__())

                    device_path = reading["id"]
                    barcode_content = reading["barcode"]

                    if barcode_content.strip().lower() == "stop":
                        print_output("Stopping setup as requested", variant="info")
                        return {idx: path for path, idx in identified_map.items()}

                    if device_path == confirmed_path:
                        selected_path = device_path
                        break

                    if device_path in identified_map:
                        existing_idx = identified_map[device_path]
                        print_output(
                            f"This scanner is already assigned as scanner #{existing_idx}",
                            variant="error",
                        )
                        continue

                    confirmed_path = device_path
                    print_output(
                        f"Scanned barcode: {barcode_content}. Please scan again with the same scanner to confirm.",
                        variant="info",
                    )

            if selected_path is not None:
                identified_map[selected_path] = current_index
                print_output(
                    f"Second scan confirmed - assigned as scanner #{current_index}",
                    variant="success",
                )
                current_index += 1

        print_output(
            f"All {total_devices} connected scanner(s) have been assigned.",
            variant="info",
        )
        return {idx: path for path, idx in identified_map.items()}
    finally:
        for task in (stdin_task, scan_task):
            if not task.done():
                task.cancel()


if __name__ == "__main__":
    try:
        module_conf_file, user_conf_file, log_level = handle_args()
        logging.basicConfig(level=logging.WARNING)
        conf = config_manager.get_config(module_conf_file, user_conf_file)

        if conf["module_enabled"] != True:
            print_output("Module not enabled - exiting", variant="success")
        else:
            setup_mode = str(conf.get("setup_mode", "location")).strip().lower()
            if setup_mode not in ("location", "indexed"):
                raise ValueError(
                    f"Invalid setup_mode '{setup_mode}'. Expected 'location' or 'indexed'."
                )

            location_list = None
            if setup_mode == "location":
                location_list = fetch_location_list(conf)

            print_output(
                "Setting up Barcode Scanning Service Module", variant="heading"
            )
            setup, old_scanner_map = multi_barcode_scan.load_scanner_map()

            if setup:
                print_output("Barcode scanner already set up", variant="success")
                answer = get_input("Redo setup? ", variant="confirm")
                if answer.lower() in ["y", "yes"]:
                    setup = False

            if not setup:
                get_input(
                    "Please ensure all barcode scanners are now connected",
                    variant="continue",
                )
                time.sleep(2)
                all_devices_by_path = bind_all(
                    multi_barcode_scan.DeviceManager.get_udev_context()
                )
                if len(all_devices_by_path.values()) == 0:
                    print_output(
                        "No barcode scanners detected - please connect and try again",
                        variant="error",
                    )
                    exit(0)

                loop = asyncio.new_event_loop()
                try:
                    if setup_mode == "indexed":
                        coro = setup_indexed_scanners(all_devices_by_path)
                    else:
                        coro = setup_locations(
                            location_list, old_scanner_map, all_devices_by_path
                        )
                    scanner_map = loop.run_until_complete(coro)
                finally:
                    release_all(all_devices_by_path)
                    loop.close()

                multi_barcode_scan.write_scanner_map(scanner_map)
                print_output("Setup complete!", variant="success")
    except Exception:
        print_output("Setup failed - please check logs", variant="error")
        print_output(traceback.format_exc(), variant="log")
