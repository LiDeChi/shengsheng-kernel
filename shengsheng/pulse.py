# Compatibility entry point. Reporting lives beside the metric definitions.
import os, sys
from metrics.report import ROOT, SPEC, MISSING, deviation, format_agent_pulse, print_pulse, pulse_payload, record

if __name__ == "__main__": print_pulse(os.getcwd(), "--agent" in sys.argv)
