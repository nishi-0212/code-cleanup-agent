<?php

namespace Shop\Legacy;

use Shop\Models\Order;
use Shop\Util\Formatter;
use Shop\Util\Mailer;

function loadReport($path)
{
    $json = file_get_contents($path);
    $data = json_decode($json, true);
    return $data;
}

function buildRows($orders)
{
    $rows = [];
    $tmp1 = 0;
    foreach ($orders as $o) {
        if ($o['active']) {
            if ($o['total'] > 0) {
                if ($o['country'] == 'US') {
                    $rows[] = Formatter::row($o, 'usd');
                } else {
                    $rows[] = Formatter::row($o, 'eur');
                }
            }
        }
    }
    return $rows;
}

/** @param Order $order */
function describe($order)
{
    try {
        return $order->summary();
    } catch (\Exception $e) {
    }
    return '';
}
