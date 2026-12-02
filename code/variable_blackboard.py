#
#   This file is part of Shoestring Barcode Scanning Service Module.
#   Copyright (c) 2024 Shoestring and University of Cambridge
#
#   Authors:
#   Greg Hawkridge <ghawkridge@gmail.com>
#
#   Shoestring Barcode Scanning Service Module is free software:
#   you can redistribute it and/or modify it under the terms of the
#   GNU General Public License as published by the Free Software
#   Foundation, either version 3 of the License, or (at your option)
#   any later version.
#
#   Shoestring Barcode Scanning Service Module is distributed in
#   the hope that it will be useful, but WITHOUT ANY WARRANTY;
#   without even the implied warranty of MERCHANTABILITY or FITNESS
#   FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
#   details.
#
#   You should have received a copy of the GNU General Public License along
#   with Shoestring Barcode Scanning Service Module.
#   If not, see <https://www.gnu.org/licenses/>.

import multiprocessing
import zmq
import logging
import json
import re
import chevron
import importlib

context = zmq.Context()
logger = logging.getLogger("main.interpretation")


class Blackboard(multiprocessing.Process):
    def __init__(self, config, zmq_conf):
        super().__init__()

        # <variable>: single | retain | static
        # single | retain | static : [<variable>]
        # <variable>:<pattern>
        # <variable>:<current value>
        self.variable_fmap, self.variable_rmap, self.patterns, self._base_blackboard = (
            process_variable_config(config["variable"])
        )
        self._blackboard = {}

        self.variable_rmap["single"].append("scanner_id")  # always a single use
        self.variable_rmap["single"].append("timestamp")  # always a single use

        self.process_package = config["processing"].get("directory", None)
        self.process_for_variable = reverse_map_processing(
            config["processing"].get("process", {})
        )
        self.processes = config["processing"].get(
            "process", {}
        )  # <variable>: [<functions>]

        for process_details in self.processes.values():
            source_var = process_details.get("apply_to")
            source_type = self.variable_fmap.get(source_var)
            if source_type:
                for out_var in process_details.get("output_as", []):
                    if out_var not in self.variable_fmap:
                        self.variable_fmap[out_var] = source_type
                        self.variable_rmap[source_type].append(out_var)

        self.triggered_by_variable = reverse_map_triggers(
            config["output"]
        )  # <variable>:[output_name]
        self.outputs = {
            item["name"]: item for item in config["output"]
        }  # <output_name>:<output>
        self.trigger_tracking = {}

        self.singles_to_clear = set()

        self.zmq_conf = zmq_conf
        self.zmq_in = None
        self.zmq_out = None

    def blackboard(self,device_id):
        if device_id not in self._blackboard:
            self._blackboard[device_id] = self._base_blackboard.copy()
        return self._blackboard[device_id]

    def do_connect(self):
        self.zmq_in = context.socket(self.zmq_conf["in"]["type"])
        if self.zmq_conf["in"]["bind"]:
            self.zmq_in.bind(self.zmq_conf["in"]["address"])
        else:
            self.zmq_in.connect(self.zmq_conf["in"]["address"])

        self.zmq_out = context.socket(self.zmq_conf["out"]["type"])
        if self.zmq_conf["out"]["bind"]:
            self.zmq_out.bind(self.zmq_conf["out"]["address"])
        else:
            self.zmq_out.connect(self.zmq_conf["out"]["address"])

    def run(self):
        self.do_connect()
        logger.info("connected")
        while True:
            # get barcode
            msg = self.get_input_message()
            try:
                device_id = msg["id"]
                blackboard = self.blackboard(device_id)
                blackboard["scanner_id"] = device_id

                barcode = msg["barcode"]
                timestamp = msg["timestamp"]
                blackboard["timestamp"] = timestamp
            except KeyError:
                logger.warning(f"Message did not not have required keys: {msg}")
                continue
            # extract variable
            variable, value = self.extract_variable(barcode)
            # apply to Blackboard
            blackboard[variable] = value
            # process hooks
            new_vars = self.process_hooks(variable, value)
            blackboard.update(new_vars)
            # evaluate triggers
            triggered_set = []
            updated_vars = list(new_vars.keys())
            updated_vars.append(variable)
            for var in updated_vars:
                triggered_set.extend(self.get_triggered(var,device_id))
            # form outputs
            outputs = self.get_outputs(triggered_set, blackboard)
            # clear single use
            self.clear_singles(blackboard)
            # dispatch outputs
            self.dispatch(outputs)

    def get_input_message(self):
        while self.zmq_in.poll(1000, zmq.POLLIN) == 0:  # blocks until a message arrives
            pass
        try:
            msg = self.zmq_in.recv(zmq.NOBLOCK)
            logger.debug(f"got {msg}")
            return json.loads(msg)
        except zmq.ZMQError:
            pass
        return {}

    def extract_variable(self, barcode):
        found_variable = None
        value = None
        for variable, pattern in self.patterns.items():
            match = re.search(pattern, barcode)
            if match:
                found_variable = variable
                value = match.group(1)
                break
        logger.debug(f"Extracted {found_variable}={value}")
        return found_variable, value

    def process_hooks(self, var_name, var_value):
        if var_name not in self.process_for_variable:
            return {}

        process_name = self.process_for_variable[var_name]
        process_details = self.processes[process_name]
        extra_args = process_details.get("extra_args", [])
        package_name = self.process_package
        module_name = process_details.get("module", None)
        process_outputs = process_details.get("output_as", [])

        if module_name is None or package_name is None:
            logger.error(
                f"Insufficient config for process {process_name} "
                f"package={package_name} module={module_name}"
            )
            return {}

        try:
            hook_module = importlib.import_module(f"{package_name}.{module_name}")
            logger.debug(f"Imported {hook_module}")
        except ModuleNotFoundError as e:
            logger.error(
                f"Trying to find module {package_name}.{module_name} "
                f"for variable {var_name} lead to exception: {e}"
            )
            return {}

        try:
            result = hook_module.function(var_name, var_value, extra_args)
            if result:
                logger.info(
                    f"Processing for {var_name} in module {package_name}.{module_name} resulted in {result}"
                )
            else:
                logger.debug(
                    f"Processing for {var_name} in module {package_name}.{module_name} did return"
                )
                result = []
        except Exception as e:
            result = []
            logger.error(
                f"Processing for {var_name} in module {package_name}.{module_name} lead to exception{e}"
            )

        lo = len(process_outputs)
        lr = len(result)
        compress_expand_result = result[0:lo]
        compress_expand_result.extend([None] * (lo - lr))
        out = dict(zip(process_outputs, compress_expand_result))
        return out

    def get_triggered(self, variable,device_id):
        if device_id not in self.trigger_tracking:
            self.trigger_tracking[device_id] = {name: set() for name in self.outputs}

        blackboard = self.blackboard(device_id)
        device_trigger_tracking = self.trigger_tracking[device_id]
        base_set = self.triggered_by_variable.get(variable, [])
        triggered_set = []

        for name in base_set:
            trigger_policy = self.outputs[name].get("trigger_policy", "any")
            trigger_set = set(self.outputs[name]["triggers"])
            if trigger_policy == "all":
                if blackboard.get(variable) is None:
                    device_trigger_tracking[name].discard(variable)
                    continue
                device_trigger_tracking[name].add(variable)
                if device_trigger_tracking[name] == trigger_set:
                    triggered_set.append(name)
                    device_trigger_tracking[name] = {
                        var
                        for var in device_trigger_tracking[name]
                        if self.variable_fmap.get(var) in ("retain", "static")
                    }
            else:
                if blackboard.get(variable) is not None:
                    triggered_set.append(name)

        logger.debug(f"Triggered set = {triggered_set}")
        return triggered_set

    def get_outputs(self, triggered_set, blackboard):
        outputs = []
        for triggered_output in triggered_set:
            outputs.append(self.form_output(triggered_output,blackboard))
        logger.debug(f"Outputs are {outputs}")
        return outputs

    def form_output(self, name, blackboard):
        config = self.outputs[name]
        topic = chevron.render(config["topic"], blackboard)
        payload = {}
        for key, variable in config["payload"].items():
            payload[key] = blackboard.get(variable)
            if variable in self.variable_rmap["single"]:
                self.singles_to_clear.add(variable)
        return {"topic": topic, "payload": payload}

    def clear_singles(self,blackboard):
        for var in self.singles_to_clear:
            blackboard[var] = None
        self.singles_to_clear.clear()

    def dispatch(self, outputs):
        for output_msg in outputs:
            logger.debug(f"Dispatching {output_msg}")
            # send
            self.zmq_out.send_json(output_msg)


def process_variable_config(variables):
    fmap = {}
    rmap = {"single": [], "retain": [], "static": []}
    patterns = {}
    initial_blackboard = {}

    for entry_name, var in variables.items():
        name = var.get("name", entry_name)
        var_type = var.get("type")

        if name is None:
            logger.warning(f"Incomplete variable in config: {var}")
            continue

        if var_type not in ["static", "single", "retain"]:
            logger.warning(f"Invalid type {var_type} for variable {name}")
            continue

        fmap[name] = var_type
        rmap[var_type].append(name)

        pattern = var.get("pattern")
        if pattern is not None:
            patterns[name] = pattern

        if var_type == "single":
            initial_blackboard[name] = None
        if var_type == "static":
            initial_blackboard[name] = var.get("value")
        if var_type == "retain":
            initial_blackboard[name] = var.get("initial")

    return fmap, rmap, patterns, initial_blackboard


def reverse_map_processing(processes):
    rmap = {}
    for process_name, process_details in processes.items():
        variable = process_details.get("apply_to", None)
        if variable:
            rmap[variable] = process_name
    return rmap


def reverse_map_triggers(outputs):
    rmap = {}
    for output in outputs:
        name = output.get("name")

        if name is None:
            logger.warning(f"Output does not have name: {output}")
            continue

        triggers = output.get("triggers", [])
        for trigger in triggers:
            if trigger in rmap:
                rmap[trigger].append(name)
            else:
                rmap[trigger] = [name]

    return rmap
