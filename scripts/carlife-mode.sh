#!/bin/sh
# carlife-mode.sh: switch this head unit between Android Auto and Baidu CarLife for an Android phone.
#
# On the car there is no menu entry for it yet (v1.0): the choice is the file carlife.on in the package folder, and
# native_service looks at the runtime copy before every connection, so a change here takes effect at the next
# connection, not at the next boot.
#
#   sh carlife-mode.sh status             what is set now
#   sh carlife-mode.sh on                 CarLife for an Android phone, over the USB cable
#   sh carlife-mode.sh off                Android Auto again (the CarLife programs stay installed)
#   sh carlife-mode.sh wireless on|off    no cable: the phone on our access point (v1.1, needs nbt_wifi)
#   sh carlife-mode.sh restart            restart the service so a running session picks the new mode up now
#
# Run it on the head unit (ssh root@169.254.199.99, password ts&SK412):
#   sh /var/opt/hmi/data/rw/NbtAndroidAutoRT/slot-a/carlife-mode.sh on
# The slot folder is the one in use (ls -l /var/opt/hmi/data/rw/NbtAndroidAutoRT/active, or the log's first line).
P=/var/opt/hmi/data/rw/NbtAndroidAutoRT
case $0 in */*) S=${0%/*} ;; *) S=. ;; esac
R=/fs/ram3/nbt-aa-native

say()
{
  echo "carlife.on:        `test -e $P/carlife.on && echo set || echo not set`"
  echo "carlife.off:       `test -e $P/carlife.off && echo set || echo not set`  (set = nbt_carlife not installed at all)"
  echo "carlife.wireless:  `test -e $P/carlife.wireless && echo set || echo not set`"
  echo "nbt_carlife:       `test -x $S/nbt_carlife && echo present in $S || echo MISSING in $S`"
  echo "runtime copy:      `test -e $R/carlife.on && echo on || echo off`  ($R)"
}

case $1 in
  status)
    say
    ;;
  on)
    touch $P/carlife.on
    rm -f $P/carlife.off
    test -x $S/nbt_carlife || echo "WARNING: no nbt_carlife in $S: nothing will happen until it is installed"
    # The running service reads the runtime copy: keep it in step with the package folder.
    test -d $R && touch $R/carlife.on
    echo "CarLife on (cable). The next Android phone goes to CarLife, not to Android Auto."
    say
    ;;
  off)
    rm -f $P/carlife.on $P/carlife.wireless
    test -d $R && rm -f $R/carlife.on $R/carlife.wireless
    echo "Android Auto on. (CarLife stays installed: 'off' as a package-wide switch is $P/carlife.off.)"
    say
    ;;
  wireless)
    case $2 in
      on)
        touch $P/carlife.wireless $P/carlife.on
        test -d $R && { touch $R/carlife.wireless $R/carlife.on; }
        echo "CarLife on, wireless (the phone joins our access point; v1.1 dispatch, needs nbt_wifi)"
        ;;
      off)
        rm -f $P/carlife.wireless
        test -d $R && rm -f $R/carlife.wireless
        echo "CarLife wireless off: back to the cable"
        ;;
      *)
        echo "usage: sh carlife-mode.sh wireless on|off" >&2
        exit 2
        ;;
    esac
    say
    ;;
  restart)
    # nbt-aa-restart.sh ends the service and its programs; the HMI plugin starts it again when the page is opened.
    if test -x $P/restart.sh; then
      sh $P/restart.sh
    elif test -x $S/nbt-aa-restart.sh; then
      sh $S/nbt-aa-restart.sh
    else
      echo "no restart.sh in $P or $S: stop native_service by hand (kill `cat $R/service.lock 2>/dev/null`)" >&2
      exit 1
    fi
    ;;
  *)
    echo "usage: sh carlife-mode.sh status|on|off|wireless on|off|restart" >&2
    exit 2
    ;;
esac
