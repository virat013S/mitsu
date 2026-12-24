package com.mitsu.app

import android.app.admin.DeviceAdminReceiver
import android.content.Context
import android.content.Intent
import android.widget.Toast

/**
 * Device-admin receiver used only for "Mitsu, lock the screen":
 * when the user activates Mitsu as a device admin (system prompt,
 * user-approved), DevicePolicyManager.lockNow() can lock the phone
 * even when the accessibility service is off. No other policies are
 * requested (see res/xml/device_admin.xml — force-lock only).
 */
class LockAdminReceiver : DeviceAdminReceiver() {
    override fun onEnabled(context: Context, intent: Intent) {
        Toast.makeText(context, "Mitsu can now lock your screen on request.", Toast.LENGTH_SHORT).show()
    }
}
