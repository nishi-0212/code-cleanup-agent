package com.example.shop;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.io.IOException;

public class InvoiceService {

    public double computeInvoice(List<Double> amounts, String region, boolean priority) {
        double total = 0;
        for (Double a : amounts) {
            if (a != null) {
                if (a > 0) {
                    if (region.equals("EU")) {
                        total += a * 1.2;
                    } else if (region.equals("US")) {
                        total += a * 1.07;
                    } else {
                        total += a;
                    }
                }
            }
        }
        if (priority && total > 100 || region.equals("EU") && total > 50) {
            total += 10;
        }
        System.out.println("Invoice total " + total);
        return total;
    }

    public List<String> lines(List<String> raw) {
        List<String> out = new ArrayList<>();
        try {
            for (String r : raw) {
                out.add(r.trim());
            }
        } catch (Exception e) {
            e.printStackTrace();
        }
        return out;
    }
}
