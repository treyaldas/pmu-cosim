sudo apt-get update
sudo apt-get install -y mininet openvswitch-switch iproute2 python3-pip python3-matplotlib
sudo service openvswitch-switch start || true
sudo modprobe sch_netem || true

# Installed system-wide because Mininet must run under sudo
sudo python3 -m pip install --break-system-packages OpenDSSDirect.py synchrophasor \
  || sudo python3 -m pip install OpenDSSDirect.py synchrophasor

echo "--- checking imports (as root, as the topology scripts will run) ---"
sudo python3 -c "import opendssdirect, synchrophasor, mininet; print('OK: opendssdirect, synchrophasor, mininet')"
python3 -c "import matplotlib; print('OK: matplotlib')"
echo "Setup complete. Put ieee13.dss (and any files it Redirects to) in this folder, then run run_experiment.py"
