package com.cxwl.ipctool

import android.app.Activity
import android.app.AlertDialog
import android.graphics.Typeface
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.BaseAdapter
import android.widget.Button
import android.widget.CheckedTextView
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import java.util.concurrent.Executors

class MainActivity : Activity() {

    private val ui = Handler(Looper.getMainLooper())
    private val pool = Executors.newFixedThreadPool(4)

    private lateinit var sadp: Sadp
    private lateinit var sadpCfg: SadpConfig
    private val devices = LinkedHashMap<String, IpcDevice>()
    private val selected = HashSet<String>()

    private lateinit var list: ListView
    private lateinit var adapter: DevAdapter
    private lateinit var status: TextView
    private lateinit var logView: TextView
    private lateinit var etStart: EditText
    private lateinit var etEnd: EditText
    private lateinit var btnMcast: Button
    private lateinit var btnScan: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        sadp = Sadp(this)
        sadpCfg = SadpConfig(this)
        setContentView(buildUi())
        log("就绪 v0.2：改 IP 先走 SADP（不依赖 HTTP 端口），失败自动退回 ISAPI")
    }

    override fun onDestroy() {
        sadp.stop()
        sadp.close()
        pool.shutdownNow()
        super.onDestroy()
    }

    // ------------------------------------------------------------------ UI
    private fun dp(v: Int) = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP, v.toFloat(), resources.displayMetrics
    ).toInt()

    private fun buildUi(): View {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(12), dp(12), dp(8))
        }

        root.addView(TextView(this).apply {
            text = "海康 IPC 运维  v0.2"
            textSize = 18f
            setTypeface(typeface, Typeface.BOLD)
        })

        status = TextView(this).apply {
            text = "设备 0 台"
            textSize = 13f
            setTextColor(0xFF607080.toInt())
            setPadding(0, dp(4), 0, dp(8))
        }
        root.addView(status)

        // 第一行按钮
        val row1 = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        btnMcast = Button(this).apply {
            text = "组播搜索"
            setOnClickListener { doMulticast() }
        }
        btnScan = Button(this).apply {
            text = "段扫描"
            setOnClickListener { doScan() }
        }
        val btnStop = Button(this).apply {
            text = "停止"
            setOnClickListener {
                sadp.stop()
                log("已停止")
            }
        }
        val btnClear = Button(this).apply {
            text = "清空"
            setOnClickListener {
                devices.clear(); selected.clear(); refresh(); log("已清空列表")
            }
        }
        row1.addView(btnMcast, weight())
        row1.addView(btnScan, weight())
        row1.addView(btnStop, weight())
        row1.addView(btnClear, weight())
        root.addView(row1)

        // IP 段
        val row2 = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        etStart = EditText(this).apply {
            hint = "起始 192.168.1.1"
            textSize = 13f
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine()
        }
        etEnd = EditText(this).apply {
            hint = "结束 192.168.1.254"
            textSize = 13f
            setSingleLine()
        }
        row2.addView(etStart, weight())
        row2.addView(TextView(this).apply { text = " — " })
        row2.addView(etEnd, weight())
        root.addView(row2)

        // 列表
        val ad = DevAdapter()
        adapter = ad
        val lv = ListView(this)
        lv.adapter = ad
        lv.dividerHeight = dp(1)
        lv.setOnItemClickListener { _, _, pos, _ ->
            val d = ad.items[pos]
            val k = d.mac.ifEmpty { d.ip }
            if (!selected.add(k)) selected.remove(k)
            ad.notifyDataSetChanged()
            updateStatus()
        }
        lv.setOnItemLongClickListener { _, _, pos, _ ->
            showDetail(ad.items[pos]); true
        }
        list = lv
        val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f)
        root.addView(list, lp)

        // 操作
        val row3 = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        row3.addView(Button(this).apply {
            text = "全选"
            setOnClickListener {
                adapter.items.forEach { selected.add(it.mac.ifEmpty { it.ip }) }
                adapter.notifyDataSetChanged(); updateStatus()
            }
        }, weight())
        row3.addView(Button(this).apply {
            text = "改 IP"
            setOnClickListener { dialogChangeIp() }
        }, weight())
        row3.addView(Button(this).apply {
            text = "校时"
            setOnClickListener { dialogPassword("批量校时") { pwd -> doTime(pwd) } }
        }, weight())
        row3.addView(Button(this).apply {
            text = "改名"
            setOnClickListener { dialogRename() }
        }, weight())
        root.addView(row3)

        // 第二排：SADP 专有操作
        val row4 = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        row4.addView(Button(this).apply {
            text = "激活"
            setOnClickListener { dialogActivate() }
        }, weight())
        row4.addView(Button(this).apply {
            text = "重启"
            setOnClickListener { dialogPassword("批量重启（SADP）") { pwd -> doReboot(pwd) } }
        }, weight())
        row4.addView(TextView(this).apply {
            text = "  SADP 通道"
            textSize = 11f
            setTextColor(0xFF8A97A5.toInt())
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        root.addView(row4)

        // 日志
        logView = TextView(this).apply {
            textSize = 11f
            setTextColor(0xFF8A97A5.toInt())
            setPadding(dp(4), dp(4), dp(4), dp(4))
            typeface = Typeface.MONOSPACE
        }
        val sv = ScrollView(this).apply {
            setBackgroundColor(0xFF1A2430.toInt())
            addView(logView)
        }
        root.addView(sv, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(96)))
        return root
    }

    private fun weight(): LinearLayout.LayoutParams =
        LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)

    // ------------------------------------------------------------- 列表适配
    private inner class DevAdapter : BaseAdapter() {
        var items: List<IpcDevice> = emptyList()
            set(v) {
                field = v
                notifyDataSetChanged()
            }

        override fun getCount() = items.size
        override fun getItem(position: Int) = items[position]
        override fun getItemId(position: Int) = position.toLong()

        override fun getView(position: Int, convertView: View?, parent: ViewGroup?): View {
            val tv = (convertView as? CheckedTextView) ?: CheckedTextView(parent!!.context).apply {
                setPadding(dp(10), dp(8), dp(10), dp(8))
                textSize = 12.5f
                maxLines = 3
                setTextColor(0xFF20262D.toInt())
            }
            val d = items[position]
            val k = d.mac.ifEmpty { d.ip }
            tv.isChecked = selected.contains(k)
            val tag = if (d.activated) "" else "  [未激活]"
            var s = "${d.ip}   ${d.model}$tag"
            s += "\n${d.mask}  ${d.mac}"
            s += "\n${d.fw}"
            if (d.result.isNotEmpty()) s += "\n${d.result}"
            tv.text = s
            return tv
        }
    }

    // ------------------------------------------------------------- 搜索
    private fun doMulticast() {
        if (sadp.running) {
            toast("正在搜索中")
            return
        }
        log("----- 组播搜索 -----")
        setBusy(true)
        sadp.searchMulticast(6, ::log) { d ->
            ui.post { upsert(d) }
        }
        ui.postDelayed({ setBusy(false) }, 6500)
    }

    private fun doScan() {
        if (sadp.running) {
            toast("正在搜索中")
            return
        }
        val a = etStart.text.toString().trim()
        val b = etEnd.text.toString().trim()
        if (a.isEmpty() || b.isEmpty()) {
            toast("请填起始和结束 IP")
            return
        }
        log("----- 跨网段扫描 $a ~ $b -----")
        setBusy(true)
        sadp.scanRange(a, b, ::log) { d ->
            ui.post { upsert(d) }
        }
        ui.postDelayed({ setBusy(false) }, 4000)
    }

    private fun upsert(d: IpcDevice) {
        val k = d.mac.ifEmpty { d.ip }
        val old = devices[k]
        if (old != null) {
            old.model = d.model.ifEmpty { old.model }
            old.sn = d.sn.ifEmpty { old.sn }
            old.ip = d.ip.ifEmpty { old.ip }
            old.mask = d.mask.ifEmpty { old.mask }
            old.gw = d.gw.ifEmpty { old.gw }
            old.httpPort = d.httpPort
            old.fw = d.fw.ifEmpty { old.fw }
            old.dhcp = d.dhcp
            old.activated = d.activated
        } else {
            devices[k] = d
            log("发现 ${d.ip}  ${d.model}")
        }
        refresh()
    }

    private fun refresh() {
        adapter.items = devices.values.toList()
        updateStatus()
    }

    private fun updateStatus() {
        status.text = "设备 ${devices.size} 台    已勾选 ${selected.size} 台"
    }

    private fun setBusy(b: Boolean) {
        btnMcast.isEnabled = !b
        btnScan.isEnabled = !b
    }

    // ------------------------------------------------------------- 操作
    private fun targets(): List<IpcDevice> {
        return devices.values.filter { selected.contains(it.mac.ifEmpty { it.ip }) }
    }

    private fun dialogChangeIp() {
        val ts = targets()
        if (ts.isEmpty()) {
            toast("请先勾选设备")
            return
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(8), dp(16), dp(8))
        }
        val eStart = edit("起始 IP", "192.168.1.101")
        val eMask = edit("子网掩码", "255.255.255.0")
        val eGw = edit("默认网关", "192.168.1.1")
        val eStep = edit("递增步长", "1")
        val ePwd = edit("设备密码", "").apply { inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD }
        listOf(eStart, eMask, eGw, eStep, ePwd).forEach { box.addView(it) }
        AlertDialog.Builder(this)
            .setTitle("给 ${ts.size} 台设备改 IP")
            .setView(box)
            .setNegativeButton("取消", null)
            .setPositiveButton("执行") { _, _ ->
                val s = eStart.text.toString().trim()
                val mask = eMask.text.toString().trim()
                val gw = eGw.text.toString().trim()
                val step = eStep.text.toString().trim().toIntOrNull() ?: 1
                val pwd = ePwd.text.toString()
                if (s.isEmpty() || mask.isEmpty()) {
                    toast("起始 IP 和掩码必填")
                    return@setPositiveButton
                }
                applyIp(ts, s, step, mask, gw, pwd)
            }
            .show()
    }

    private fun applyIp(ts: List<IpcDevice>, startIp: String, step: Int,
                        mask: String, gw: String, pwd: String) {
        val parts = startIp.split(".").mapNotNull { it.toIntOrNull() }
        if (parts.size != 4) {
            toast("起始 IP 格式不对")
            return
        }
        var base = (parts[0] shl 24) or (parts[1] shl 16) or (parts[2] shl 8) or parts[3]
        log("开始改 IP：起点 $startIp 步长 $step（先 SADP，失败退 ISAPI）")
        ts.forEachIndexed { i, d ->
            val v = base + i * step
            val newIp = "${(v ushr 24) and 255}.${(v ushr 16) and 255}.${(v ushr 8) and 255}.${v and 255}"
            d.result = "执行中…"
            pool.execute {
                var ok = false
                var msg = ""
                // 1) SADP 通道：不依赖 HTTP，端口被改/Web 关闭也能改
                if (pwd.isNotEmpty() && d.mac.matches(Regex("([0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}"))) {
                    val r = sadpCfg.updateNetwork(d.mac, pwd, newIp, mask, gw, false, d.ip)
                    if (r.success) {
                        ok = true
                        msg = "SADP 改 IP → $newIp"
                    } else {
                        msg = "SADP 失败（${r.message}）"
                    }
                }
                // 2) ISAPI 通道兜底
                if (!ok) {
                    val r2 = try {
                        Isapi(d.ip, d.httpPort, "admin", pwd).setIp(newIp, mask, gw)
                    } catch (e: Exception) {
                        false to "ISAPI 异常：${e.message}"
                    }
                    ok = r2.first
                    msg = if (ok) "ISAPI 改 IP → $newIp" else "$msg / ${r2.second}"
                }
                val finalOk = ok
                val finalMsg = msg
                ui.post {
                    d.result = (if (finalOk) "✔ " else "✘ ") + finalMsg
                    adapter.notifyDataSetChanged()
                    log("${d.ip} → $finalMsg")
                }
            }
        }
    }

    private fun dialogActivate() {
        val ts = targets()
        if (ts.isEmpty()) {
            toast("请先勾选设备")
            return
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(8), dp(16), dp(8))
        }
        val ePwd = edit("初始密码（8~16 位，含两类字符）", "").apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        box.addView(ePwd)
        AlertDialog.Builder(this)
            .setTitle("激活 ${ts.size} 台设备（SADP）")
            .setView(box)
            .setNegativeButton("取消", null)
            .setPositiveButton("执行") { _, _ ->
                val pwd = ePwd.text.toString()
                if (pwd.length < 8) {
                    toast("密码至少 8 位")
                    return@setPositiveButton
                }
                ts.forEach { d ->
                    d.result = "执行中…"
                    pool.execute {
                        val r = sadpCfg.activate(d.mac, pwd, d.ip)
                        ui.post {
                            d.result = (if (r.success) "✔ " else "✘ ") + r.message
                            adapter.notifyDataSetChanged()
                            log("激活 ${d.ip} → ${r.message}")
                        }
                    }
                }
            }
            .show()
    }

    private fun doReboot(pwd: String) {
        targets().forEach { d ->
            d.result = "执行中…"
            pool.execute {
                val r = sadpCfg.reboot(d.mac, pwd, d.ip)
                ui.post {
                    d.result = (if (r.success) "✔ " else "✘ ") + r.message
                    adapter.notifyDataSetChanged()
                    log("重启 ${d.ip} → ${r.message}")
                }
            }
        }
    }

    private fun dialogRename() {
        val ts = targets()
        if (ts.isEmpty()) {
            toast("请先勾选设备")
            return
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(8), dp(16), dp(8))
        }
        val ePrefix = edit("名称前缀", "CAM-")
        val eNo = edit("起始序号", "1")
        val ePwd = edit("设备密码", "").apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        listOf(ePrefix, eNo, ePwd).forEach { box.addView(it) }
        AlertDialog.Builder(this)
            .setTitle("按勾选顺序改名")
            .setView(box)
            .setNegativeButton("取消", null)
            .setPositiveButton("执行") { _, _ ->
                val prefix = ePrefix.text.toString()
                val no = eNo.text.toString().toIntOrNull() ?: 1
                val pwd = ePwd.text.toString()
                ts.forEachIndexed { i, d ->
                    val name = prefix + String.format("%02d", no + i)
                    d.result = "执行中…"
                    pool.execute {
                        val (ok, msg) = try {
                            Isapi(d.ip, d.httpPort, "admin", pwd).setName(name)
                        } catch (e: Exception) {
                            false to "异常：${e.message}"
                        }
                        ui.post {
                            d.result = (if (ok) "✔ " else "✘ ") + msg
                            adapter.notifyDataSetChanged()
                        }
                    }
                }
            }
            .show()
    }

    private fun doTime(pwd: String) {
        val ts = targets()
        ts.forEach { d ->
            d.result = "执行中…"
            pool.execute {
                val (ok, msg) = try {
                    Isapi(d.ip, d.httpPort, "admin", pwd).setTime()
                } catch (e: Exception) {
                    false to "异常：${e.message}"
                }
                ui.post {
                    d.result = (if (ok) "✔ " else "✘ ") + msg
                    adapter.notifyDataSetChanged()
                    log("${d.ip} $msg")
                }
            }
        }
    }

    private fun dialogPassword(title: String, onOk: (String) -> Unit) {
        if (targets().isEmpty()) {
            toast("请先勾选设备")
            return
        }
        val e = edit("设备密码", "").apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        val box = LinearLayout(this).apply {
            setPadding(dp(16), dp(8), dp(16), dp(8))
            addView(e)
        }
        AlertDialog.Builder(this)
            .setTitle(title)
            .setView(box)
            .setNegativeButton("取消", null)
            .setPositiveButton("执行") { _, _ -> onOk(e.text.toString()) }
            .show()
    }

    private fun showDetail(d: IpcDevice) {
        val msg = """
            型号：${d.model}
            序列号：${d.sn}
            IP：${d.ip}
            掩码：${d.mask}
            网关：${d.gw}
            MAC：${d.mac}
            HTTP/命令端口：${d.httpPort} / 8000
            固件：${d.fw}
            DHCP：${if (d.dhcp) "是" else "否"}
            已激活：${if (d.activated) "是" else "否"}
        """.trimIndent()
        AlertDialog.Builder(this).setTitle("设备详情").setMessage(msg)
            .setPositiveButton("关闭", null).show()
    }

    private fun edit(hintText: String, def: String): EditText =
        EditText(this).apply {
            hint = hintText
            setText(def)
            textSize = 13f
            setSingleLine()
        }

    private fun toast(s: String) = Toast.makeText(this, s, Toast.LENGTH_SHORT).show()

    private fun log(s: String) {
        ui.post {
            logView.append(s + "\n")
            if (logView.lineCount > 200) logView.text = logView.text.takeLast(4000)
        }
    }
}
