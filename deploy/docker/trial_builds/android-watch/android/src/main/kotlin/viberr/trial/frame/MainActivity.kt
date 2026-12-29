package viberr.trial.frame

import android.app.Activity
import android.os.Bundle
import android.widget.TextView

class MainActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.frame_budget)
        (findViewById(R.id.frame_budget) as TextView).text =
            getString(R.string.frame_budget, remainingFrames(60, 15))
    }
}

fun remainingFrames(total: Int, used: Int): Int = (total - used).coerceAtLeast(0)
