#!/bin/sh
# detect hardware and load modules
# Copyright (C) James Budiono 2013, 2015
# License: GPL Version 3 or later.
#
# originally from Bering uClibc: http://lists.busybox.net/pipermail/busybox/2011-January/074340.html 
# Rewritten from scratch for better performance.
#
# Parameter: 
# - DRV_WAIT   - number of seconds to wait between scans (default zero)
# - DRV_DEBUG  - load modules one by one (slower), for troubleshooting crashes
# - DRV_LOADER - event/legacy (default is legacy)

### params
DRV_WAIT=${DRV_WAIT:-0}
DRV_LOADER=${DRV_LOADER:-legacy}
[ -z "$DRV_DEBUG" ] && grep -q DRV_DEBUG /proc/cmdline && DRV_DEBUG=yes

### helpers
install_handler() {
	HOTPLUG_PATH=/proc/sys/kernel/hotplug
	if [ -e $HOTPLUG_PATH ]; then
		### module loading may trigger more devices, get our handler ready
		echo > /dev/mdev.seq
		echo /sbin/mdev > $HOTPLUG_PATH	# /etc/mdev.conf must be configured
	else
		DRV_LOADER=legacy # no hotplug handler, can't replay
	fi
	unset HOTPLUG_PATH
}

event_loader() {
	find /sys -type f -name 'uevent' | while read dev_event; do
		echo 'add' > $dev_event
	done
	[ $DRV_WAIT -gt 0 ] && sleep $DRV_WAIT
	unset dev_event
}

legacy_loader() {
	scan_devices() {
		find /sys/devices -name uevent | xargs sed '/MODALIAS/!d; s/.*=//' | 
		sort | uniq
	}
	
	MODALIAS=$(scan_devices)
	TMODALIAS=""
	while [ $(echo "$MODALIAS"|wc -l) -gt $(echo "$TMODALIAS"|wc -l) ]; do
		if ! [ "$DRV_DEBUG" ]; then
			# load all at the same time - this is very fast
			echo "$MODALIAS" | xargs modprobe -a
		else
			# load one at a time and show what we're loading
			for m in $MODALIAS; do
				echo $m
				modprobe $m
			done
			echo
		fi
		echo Probed $(echo "$MODALIAS"|wc -l) modaliases
		[ $DRV_WAIT -gt 0 ] && sleep $DRV_WAIT
		TMODALIAS="$MODALIAS"
		MODALIAS=$(scan_devices)
	done
	unset MODALIAS TMODALIAS m scan_devices
}

### main
install_handler
printf "Detecting hardware and loading modules "
case "$DRV_LOADER" in
	event)
		[ $DRV_WAIT -gt 0 ] || DRV_WAIT=1 # sleep 2s at least	
		echo "($DRV_WAIT seconds event delay) ..."
		event_loader  ;;
	legacy|*)
		echo "($DRV_WAIT seconds delay between scans) ..."
		legacy_loader ;;
esac
echo Hardware detect completed.	
unset install_handler legacy_loader event_loader
