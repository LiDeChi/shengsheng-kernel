"""Legacy Pulse import and command names."""
from metrics import ROOT, SPEC
from metrics.pulse import MISSING, deviation, format_agent_pulse, print_pulse, pulse_payload, record

if __name__ == "__main__":
    import sys
    from pathlib import Path
    print_pulse(Path.cwd(), "--agent" in sys.argv)
