import datetime
import os
import re
import time


def local_timezone():
    return datetime.datetime.now().astimezone().tzinfo


def replace_placeholders(template, replacements):
    result = template
    for key, value in replacements.items():
        result = result.replace(key, str(value))
    return result
