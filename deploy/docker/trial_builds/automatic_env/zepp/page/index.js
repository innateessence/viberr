import { createWidget, widget, align } from "@zos/ui";
import { screenLabel } from "../demo.mjs";

Page({
  build() {
    createWidget(widget.TEXT, {
      x: 0,
      y: 164,
      w: 480,
      h: 152,
      color: 0xffffff,
      text_size: 48,
      align_h: align.CENTER_H,
      align_v: align.CENTER_V,
      text: screenLabel(3),
    });
  },
});
