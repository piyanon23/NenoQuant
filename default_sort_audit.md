# สรุป Default Sort เริ่มต้นของทุกหน้าและทุกตาราง (ทั้งระบบ PAT)

ตรวจสอบจากโค้ดจริงทั้งฝั่ง Frontend (`pat-web`) และ Backend (`lease-management-service`, `asset-management-service`, `utilities-service`, `auth-service`) ณ วันที่ 2 ธ.ค. 2026

> [!NOTE]
> - ทุกรายการอ้างอิงตามลำดับเมนูในระบบ (`AppSider.tsx` + `th.json`)
> - ระบุว่า **`(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)`** เมื่อค่า sort เริ่มต้นใช้ PK หรือ timestamp ที่ไม่ได้แสดงเป็นคอลัมน์บนตารางโดยตรง
> - **ไม่มีหน้าตารางรายการใดในระบบที่หลุดไป `ORDER BY (SELECT NULL)` (ไม่เรียงเลย)** ณ ตอนโหลดครั้งแรก ทุกหน้ามีลำดับตั้งต้นชัดเจน

---

## 1. สรุปภาพรวมและสถานะทรัพย์สิน

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **สรุปภาพรวมและสถานะทรัพย์สิน**<br>`/manage/propertyInformation/dashboard` | งวดที่ค้างมากที่สุด 10 อันดับ | **จำนวนงวดที่ค้างชำระ** (`months DESC`) → **ค้างชำระ (บาท)** (`amount DESC`) → **เลขที่สัญญา** (`contract_no ASC`) | BE |

---

## 2. จัดการข้อมูลทรัพย์สิน

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ค้นหาทะเบียนทรัพย์สิน**<br>`/manage/propertyInformation` | ตารางหลัก | **วันที่ดำเนินการ** (`created_date DESC`) → tiebreak `asset_id DESC` | FE + BE |
| **ลงทะเบียนทรัพย์สิน**<br>`/manage/propertyInformation/register` | หน้าฟอร์ม — ตารางรายการอาคารบนที่ดิน (Inline) | ไม่มี (เรียงตามลำดับที่เพิ่ม) | None |
| ↳ *Modal: เลือกข้อมูลอาคาร* | `HasBuildingModal` | **รหัสทรัพย์สิน** (`asset_code DESC`) → tiebreak `asset_id DESC` | FE + BE |

---

## 3. จัดการข้อมูลผู้เช่า / ใช้

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ค้นหาทะเบียนผู้เช่า**<br>`/tenant/search` | ตารางหลัก | **รหัสลูกหนี้** (`tenantCode ASC`) → **เลขที่สัญญา** (`contract_no DESC`) → `tenant_id ASC, selected_contract_id ASC`<br>*(กรณีเพิ่งบันทึกแล้ว redirect กลับมา: วันที่แก้ไข/สร้างล่าสุด `COALESCE(updated_date, created_date) DESC`)* | FE + BE |
| **ลงทะเบียนผู้เช่า**<br>`/tenant/add` | หน้าฟอร์ม — ตารางสมาชิกกลุ่มผู้เช่า (Inline) | ไม่มี (เรียงตามลำดับที่เพิ่ม) | None |
| **ลงทะเบียนผู้เช่า / ผู้ใช้บริการ**<br>`/tenant/registration` | ตารางหลัก | วันที่แก้ไข/สร้างล่าสุดของผู่เช่าหรือสัญญา (`updatedDate DESC NULLS LAST`) → `key ASC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |
| **ตรวจสอบยอดหนี้ค้างชำระ**<br>`/tenant/checkOutstandingBalance` | ตารางหลัก | วันที่แก้ไขข้อมูลผู้เช่าล่าสุด (`mtu.updated_date DESC`) → tiebreak `tenant_id DESC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |

---

## 4. จัดการข้อมูลสัญญา

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ทะเบียนสัญญาเช่า**<br>`/manage/leaseRegistration` | ตารางหลัก (เหมือนกันทั้ง 8 แท็บ) | `contract_id DESC` — สัญญาที่สร้างล่าสุดก่อน *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |

---

## 5. จัดการข้อมูลภาษีที่ดินและสิ่งปลูกสร้าง (กทท.)

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **โฉนด**<br>`/manage/tax/deed` | แท็บ 1: ทะเบียนโฉนด | **เลขที่โฉนด** (`deedNo` / `deed_key ASC`) | FE + BE |
| ↳ แท็บ 2: สรุปการใช้ที่ดิน | `PatSummaryTable` | แถวคงที่ (ในเขต/นอกเขต/รวม), คอลัมน์ 8 ประเภทเรียง `sortBy ASC` *(กราฟแท่งเรียง `value DESC`)* | FE + BE |
| **สิ่งปลูกสร้าง**<br>`/manage/tax/building` | ตารางหลัก | **รหัส SAP** (`sapCode ASC`) → tiebreak `asset_id ASC` *(BE fallback หากไม่ส่งคือ `asset_code ASC`)* | FE (+BE tiebreak) |
| **ข้อมูลพื้นฐาน อัตราภาษี อัตราการจัดเก็บ**<br>`/manage/tax/basic` | แท็บ 1: บัญชีราคาประเมินที่ดิน | **โฉนด** (`deedNo` / `assessed_capital_code ASC`) → `assessed_capital_id DESC` | FE + BE |
| ↳ แท็บ 2: บัญชีราคาประเมินสิ่งปลูกสร้าง | ตารางราคาประเมินสิ่งปลูกสร้าง | **รหัส** (`code` / `building_code ASC`) → `building_rate_id ASC` | FE + BE |
| ↳ แท็บ 3: ค่าเสื่อม | `TaxDepreciationMatrix` | **ประเภท** (`buildingTypeName ASC`) → `buildingTypeId ASC` | FE (BE sort) |
| ↳ แท็บ 4: อัตราการเสียภาษี | การ์ด อยู่อาศัย / การค้า | **ช่วงฐานประเมินเริ่มต้น** (`levelMin ASC`) แยกตามกลุ่มอยู่อาศัย → การค้า | FE + BE |
| ↳ แท็บ 5: อัตราการจัดเก็บ | ตารางอัตราการจัดเก็บ | **อัตราการจัดเก็บ (%)** (`rate` / `pc ASC`) → `tax_year ASC, tax_basic_id ASC` | FE |
| ↳ แท็บ 6: อัตราเฉลี่ย กทท. | ตารางอัตราเฉลี่ย | **เขต** (`district ASC`) → `year DESC` | FE + BE |
| ↳ *Modal: ประวัติ Master Auto* | `MasterAutoLogModal` | **วันเวลาที่รัน** (`run_at DESC`) → `log_id DESC` | BE |
| **รายละเอียดการคำนวณภาษี (เก็บผู้เช่า)**<br>`/manage/tax/tenant` | แท็บ 1: เรียกเก็บผู้เช่า | **เลขที่สัญญา** (`contract_no ASC`, ว่างอยู่ท้าย) → **โฉนด** (`deed_sort_key ASC`, ว่างอยู่ท้าย) → `tax_tenant_bill_id DESC` | BE |
| ↳ แท็บ 2: คำนวณผู้เช่ารายย่อย | `TenantCalcTab` | **โฉนด** (`deedNo ASC`) → `tenantSmallId DESC` | FE |
| ↳ แท็บ 3: คำนวณผู้เช่าชั่วคราว | `TenantCalcTab` | **โฉนด** (`deedNo ASC`) → `tenantTempId DESC` | FE |
| **รายงานเรียกเก็บภาษีที่ดินและสิ่งปลูกสร้าง (ประจำปี)**<br>`/manage/tax/annual-report` | Layout B (ค่าเริ่มต้น เช่น เช่าเชิงพาณิชย์) | **โฉนด** (`deedNo ASC`, ว่างอยู่ท้าย) → **เลขที่สัญญา** (`contractNo ASC`) → `taxTenantBillId ASC` | FE + BE |
| ↳ Layout A (รายงานอาคาร) | ตารางสิ่งปลูกสร้าง | **เลขที่สัญญา** (`contractNo ASC`, ว่างอยู่ท้าย) → `taxTenantBillId ASC` | FE + BE |
| **วิเคราะห์ข้อมูล**<br>`/manage/tax/analyze` | ตารางหลัก | **เลขที่สัญญา** (`contractNo ASC`) → `contract_id ASC` | FE + BE |
| *(ซ่อนจากเมนู)* **สรุปภาษีประจำปี (กทท.)**<br>`/manage/tax/patsummary` | แท็บ 1: สรุปการใช้ที่ดิน / รายการไม่ถูกนับ | ตารางสรุป: แถวคงที่ คอลัมน์ `sortBy ASC`<br>รายการไม่ถูกนับ: **สาเหตุ** (`issue ASC`) → **เลขที่โฉนด** (`land_deed_no ASC`) → `tax_land_use_id ASC` | FE + BE / BE |
| ↳ แท็บ 2: Dashboard | Top 10 ผู้เช่า | **ภาษี/ปี** (`taxAmount DESC`) | FE + BE |

---

## 6. จัดการข้อมูลภาษีที่ดินและสิ่งปลูกสร้าง (เขต)

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **รายการชำระภาษีประจำปี**<br>`/manage/tax/taxlist` | ตารางหลัก | **โฉนด** (`deedNo ASC`, ว่างอยู่ท้าย) → `taxLandId ASC` | FE + BE |
| **ภาพรวมสัญญา**<br>`/manage/tax/contract` | ตาราง 1: รายการสัญญาหลัก | **เลขที่สัญญา** (`contractNo ASC`) | FE + BE |
| ↳ ตาราง 2: สรุปตามประเภททรัพย์สิน | `byRentType` | ลำดับคงที่: ที่ดิน (`LAND`) → อาคาร (`BUILDING`) → ที่ดินและอาคาร (`LAND_BUILDING`) | BE |
| **รายการคำนวณอัตราเฉลี่ย**<br>`/manage/tax/taxcalc` | ตารางหลัก (ทุกแท็บเขต PK/RD/KT) | **ฐาน** (`baseNo ASC`, null อยู่ท้าย) | FE + BE |
| **รายงานชำระภาษีประจำปี**<br>`/manage/tax/payment-report` | แบบ ภ.ด.ส.7 (`PDS7`) | **โฉนด** (`deedNo ASC` แบบตัวเลข, ว่างอยู่ท้าย) → `taxLandId ASC` | BE |
| ↳ แบบอัตราก้าวหน้า (`PROGRESSIVE`) | `ProgressiveTaxCalculation` | **ลำดับ (ฐาน)** (`base_no ASC`) → การใช้ประโยชน์ (`O` ก่อน) → ขั้นบันได (`lo ASC`) | BE |
| ↳ แบบการใช้ที่ดินฯ (`LAND_USE`) | `LandUseReport` (ที่ดิน / ทั้งหมด) | **โฉนด** (`deedNo ASC`, ว่างอยู่ท้าย) → `taxLandId ASC` | BE |
| **รายการชำระภาษีตามใบสำคัญจ่าย (Voucher)**<br>`/manage/tax/voucher` | ตารางหลัก | **เลขที่ Voucher** (`voucherNo ASC`, ว่างอยู่ท้าย) → `voucher_id DESC` | FE + BE |
| **สรุปรายการชำระภาษีประจำปี**<br>`/manage/tax/taxsummary` | แท็บ 1: สรุปรายได้ ค่าใช้จ่ายฯ | **เขต** (`districtName ASC`) → ประเภทการใช้ประโยชน์ (`useTypeId ASC`) → รายการ (`itemOrder ASC`) | FE + BE |
| ↳ แท็บ 2: Dashboard | Sub-tab ภาษี / ใบแจ้งหนี้ / เปรียบเทียบ | ภาษี: ลำดับคงที่ 4 รายการ<br>ใบแจ้งหนี้ & เปรียบเทียบ: **เขต** (`districtName ASC` / `tax_district_code ASC`) + แถวรวมท้ายตาราง | BE |

---

## 7. จัดการข้อมูลการประกันภัย

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ค้นหาข้อมูลประกัน**<br>`/insurance/search` | ตารางหลัก (จัดกลุ่มตามประเภทย่อย) | 1) กลุ่มประเภทย่อยทรัพย์สิน (`assetSubTypeId ASC`)<br>2) **รหัสทรัพย์สิน** (`assetCode ASC`) → `policyYear DESC, policyId DESC, detId, sourceTable ASC` | FE + BE |
| **บริษัทประกันภัย**<br>`/insurance/insurancecompany` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | FE |
| **Voucher**<br>`/insurance/Voucher` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | FE |
| **กรมธรรม์ประกันภัย**<br>`/insurance/Policy` | ตารางหลัก | วันที่อัปเดต/สร้างล่าสุด (`lastActivityDate` = `COALESCE(updated_date, created_date) DESC`) → `policyId DESC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | FE + BE |
| ↳ หน้า View / Edit / Add | ตารางรายการทรัพย์สินในกรมธรรม์ (6 ประเภท) | **รหัส SAP** (`sapCode ASC` — client-side `defaultSortOrder: 'ascend'`) | FE |
| ↳ *Modal ค้นหาทรัพย์สิน* | `*Search.tsx` | `asset_id DESC` *(ฟิลด์ภายใน)* | BE |
| **Copy ข้อมูลกรมธรรม์**<br>`/insurance/CopyPolicyInfo` | ตารางหลัก (เลือกกรมธรรม์ต้นทาง) | วันที่สร้าง (`createdDate DESC`) → `policyId DESC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | FE + BE |
| ↳ หน้า Copy Form (`/add`) | ตารางต้นทาง/ปลายทาง & ตารางทรัพย์สิน | ตารางต้นทาง/ปลายทาง: ไม่มี (ตามลำดับที่เลือก)<br>ตารางทรัพย์สิน: `det_id ASC` (`ins_bld_id` / `vessels_id` / `ins_veh_id` / `ins_mcn_id ASC`) | None / BE |
| **วิเคราะห์ข้อมูล**<br>`/insurance/Analytics` | ตารางหลัก | **รหัสทรัพย์สิน** (`assetCode ASC`) → `sortPolicyId, sortAssetId, sortDetId ASC` | FE + BE |
| **สรุปค่าเบี้ยประกัน**<br>`/insurance/PremiumSummary` | ตารางหลัก | **กรมธรรม์เลขที่** (`insuranceNumber ASC`) → `sortPolicyId, sortAssetId, sortDetId ASC` | FE + BE |
| **คำนวณทุนประกันภัย**<br>`/insurance/capital-calculation` | ตารางรายการปี | **รายการ (ปี)** (`policyYear DESC` — ปีล่าสุดก่อน) | FE + BE |
| ↳ หน้าตารางคำนวณ (`/calculation`) | `CalculationTable` | **รหัสทรัพย์สิน** (`assetCode ASC`) | FE + BE |
| **คำนวณทุนประกันภัย (ใหม่)**<br>`/insurance/capital-calculation-v2` | ตารางรายการปี | **รายการ (ปี)** (`policyYear DESC` — ปีล่าสุดก่อน) | FE + BE |
| ↳ หน้าตารางคำนวณ (`/calculation`) | แท็บ อาคาร กทท. (`O`) / อาคารพาณิชย์ (`B`) | 1) กลุ่ม (`groupId ASC`: แท็บ `O` ตามประเภทย่อยทรัพย์สิน, แท็บ `B` ตามถนน)<br>2) **รหัสทรัพย์สิน** (`assetCode ASC`) → `assetId ASC` | FE + BE |
| **ราคากลางมาตรฐาน**<br>`/insurance/standard-reference-price` | ตารางหลัก | **รหัสบัญชีมาตรฐาน** (`standardCode ASC`) → `id ASC` | FE + BE |
| **ประเภทเบี้ยประกันภัย**<br>`/insurance/InsuranceCategory` | ตารางหลัก | **วันที่ทำรายการ** (`actionDate` = `COALESCE(updated_date, created_date) DESC`) → `id DESC` | FE + BE |

---

## 8. รายได้รอเรียกเก็บ

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ตารางรายได้รอเรียกเก็บ**<br>`/OtherInvoiceManagement/PendingInvoice/search` | รายงานสรุป *(ตัวเลือกเดียวที่เปิดใช้งาน)* | `contract_id DESC` *(ฟิลด์ภายใน)* → ภายในสัญญาเรียง **Period Start** (`start_date ASC`) → `contract_detail_id ASC` | BE |
| **ตารางการคำนวณหนี้**<br>`/OtherInvoiceManagement/InvoiceCalculation/search` | รายลูกหนี้ (8 แท็บประเภทหนี้) | • ข้อมูลที่บันทึกแล้ว: **ลำดับ** (`seq_no ASC`, `debt_calculation_detail_id ASC`)<br>• ดึงจาก SAP (ยังไม่บันทึก): **วันที่เริ่มนับ** (`faedt ASC`) → **เลขที่ใบแจ้งหนี้** (`xblnr ASC`) → `sap_ar_balance_id ASC` | BE |
| ↳ สรุปการคำนวณหนี้ | 3 ตาราง (รายการหนี้ / รายละเอียดเพิ่มเติม / สรุปหนี้ค้างชำระ) | • บันทึกแล้ว: **ลำดับ** (`seq_no ASC`, `debt_calculation_item_id ASC`) แยกตาม section<br>• ยังไม่บันทึก: ลำดับคงที่ `RENT → TAX → INS → WATER → ELEC → RBILL → DFINE → OTHER` | BE |

---

## 9. จัดการใบแจ้งหนี้อื่นๆ

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **จัดการใบแจ้งหนี้อื่นๆ**<br>`/OtherInvoiceManagement/OtherInvoice/search` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `invoiceId DESC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |
| **ประมวลผลใบแจ้งหนี้อื่นๆ**<br>`/OtherInvoiceManagement/InvoiceProcessing/search` | ตารางหลัก | **เลขที่ใบแจ้งหนี้** (`invoiceNo ASC`) | BE |
| **โอนข้อมูลสู่ SAP**<br>`/OtherInvoiceManagement/TransferToSAP/search` | ตารางหลัก | `batchId DESC` — ไฟล์ล่าสุดก่อน *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |
| **รายงานการปฏิบัติ**<br>`/OtherInvoiceManagement/OperationReport/search` | ตารางหลัก | **เลขที่ใบแจ้งหนี้** (`invoiceNo ASC`) | BE |

---

## 10. การประมวลผล

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ค้นหาใบแจ้งหนี้**<br>`/processing/invoice-search/search` | ตารางหลัก | `invoice_process_id DESC` (`id DESC`) — ใบแจ้งหนี้ล่าสุดก่อน *(ฟิลด์ภายใน)* | BE |
| **ประมวลผลใบแจ้งหนี้**<br>`/processing/invoice-process/search` | ตารางหลัก (ค่าเช่า / ค่าน้ำ / ค่าไฟ / ค่าโทรศัพท์) | `invoice_process_id ASC` — แสดงตาม **ลำดับ** 1..N *(ฟิลด์ภายใน)* | BE |
| **โอนข้อมูลสู่ SAP**<br>`/processing/transfer-sap/search` | ตารางหลัก (รายการไฟล์ SAP) | `batchId DESC` — ไฟล์ล่าสุดก่อน *(ฟิลด์ภายใน)* | BE |
| ↳ *Modal: รายละเอียด Batch* | Summary Modal | `invoice_process_id ASC` *(ฟิลด์ภายใน)* | BE |
| **วิเคราะห์ข้อมูล**<br>`/processing/data-analysis/search` | ตารางปีปฏิทิน & ปีงบประมาณ | **รหัสทรัพย์สิน** (`asset_code ASC`) *(คอลัมน์เดือนเรียง `invoice_month ASC`)* | BE |

---

## 11. ตรวจสอบการชำระเงิน

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ชำระเงิน**<br>`/PaymentVerification/Payment/search` | ตารางหลัก | `id DESC` (`invoice_process_id` / `invoice_id DESC`) — รายการล่าสุดก่อน *(ฟิลด์ภายใน)* | BE |
| **ใบแทนใบเสร็จ**<br>`/PaymentVerification/ReplacementInvoice/search` | ตารางหลัก | `transaction_id DESC` (`id DESC`) — รายการล่าสุดก่อน *(ฟิลด์ภายใน)* | BE |

---

## 12. ตั้งค่าระบบ

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ตั้งค่าประเภททรัพย์สิน**<br>`/settings/assetTypes` | ตารางหลัก | `assetTypeId ASC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |
| **ตั้งค่าทำเล**<br>`/settings/location` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) *(ตารางแสดง "วันที่ดำเนินการล่าสุด")* | BE |
| **ตั้งค่าประเภทที่อยู่อาศัย**<br>`/settings/residenceTypes` | ตารางหลัก | `roomTypeId ASC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |
| **ตั้งค่าวัตถุประสงค์สัญญาเช่า**<br>`/settings/purpose` | ตารางหลัก | **วันที่ดำเนินการล่าสุด** (`COALESCE(updated_date, created_date) DESC`) | BE |
| *(เมนูภายใน)* **ตั้งค่าประเภทข้อมูลสัญญา**<br>`/settings/contractDataType` | ตารางหลัก | **ที่มา** (`isSystem DESC` — มีมากับระบบขึ้นก่อน) → **รหัส** (`code ASC`) | BE |
| **ตั้งค่ารูปแบบเลขที่ใบแจ้งหนี้ (Prefix)**<br>`/settings/invoicePrefix` | ตารางหลัก | `inv_prefix_id DESC` *(ฟิลด์ภายใน / ไม่แสดงคอลัมน์)* | BE |
| ↳ *Modal: เปิดปีงบใหม่ (Preview)* | ตาราง Preview | **รหัส Prefix** (`inv_prefix_code ASC`) | BE |
| **ตั้งค่าประเภทบริการใบแจ้งหนี้อื่นๆ**<br>`/settings/invoiceFormat` | ตารางหลัก | วันที่สร้าง (`createDate DESC`) → `invoiceTypeId DESC` | BE |
| **ตั้งค่าประเภทย่อยใบแจ้งหนี้อื่นๆ**<br>`/settings/invoiceSubType` | ตารางหลัก | วันที่สร้าง (`created_date DESC`) → `invoice_sub_type_id DESC`<br>*(หมายเหตุ: ถ้ากดล้าง sort จะสลับเป็น BE fallback: `invoice_type_name ASC, RC rate DESC, invoice_sub_type_name ASC`)* | FE + BE |
| **ตั้งค่าประเภทใบแจ้งหนี้**<br>`/settings/invoiceProcessType` | ตารางหลัก | วันที่สร้าง (`created_date DESC`) → `invoice_process_type_id DESC`<br>*(หมายเหตุ: ถ้ากดล้าง sort จะสลับเป็น BE fallback: `invoice_prefix ASC, invoice_process_type_id DESC`)* | FE + BE |
| **ตั้งค่าประเภทย่อยใบแจ้งหนี้**<br>`/settings/invoiceProcessSubType` | ตารางหลัก | **ประเภทใบแจ้งหนี้** (`invoiceTypeName ASC`) → `isort ASC` → `invoiceProcessSubTypeId ASC` | BE |
| **ตั้งค่าอัตราการคำนวณดอกเบี้ย**<br>`/settings/interestRateCal` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) | BE |
| **ตั้งค่ารอบเวลานัดหมาย**<br>`/settings/appointment` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `slotId DESC` | BE |
| ↳ หน้าประวัติ (`/settings/appointment/history`) | ตารางประวัติ | `slot_id ASC` *(ฟิลด์ภายใน)* | FE + BE |
| **ตั้งค่าประเภทการนัดหมาย**<br>`/settings/appointmentType` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `appointmentTypeId DESC` | BE |
| **ตั้งค่าสถานะการนัดหมาย**<br>`/settings/appointmentStatus` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `statusId DESC` | BE |
| **ตั้งค่าสถานะเอกสารตามโมดูล**<br>`/settings/documentStatus` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `statusId DESC` | BE |
| **ตั้งค่ารหัสบัญชี ERP**<br>`/settings/erpCode` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `erpCodeId DESC` | BE |
| **ตั้งค่าช่องทางชำระเงิน**<br>`/settings/paymentChannel` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `channelId DESC` | BE |
| **ตั้งค่ากฎการจองนัดหมาย**<br>`/settings/appointmentRule` | *(ไม่มีตาราง — หน้าฟอร์ม)* | — | — |
| **ตั้งค่าติดต่อเจ้าหน้าที่**<br>`/settings/contactStaff` | *(ไม่มีตาราง — หน้าฟอร์ม)* | — | — |
| **ตั้งค่าข่าวประชาสัมพันธ์**<br>`/settings/advertiseNews` | ตารางหลัก | `newsId ASC` *(ฟิลด์ภายใน)*<br>*(หมายเหตุ: ถ้ากดล้าง sort จะสลับเป็น BE tiebreak `newsId DESC`)* | FE |
| **ตั้งค่าการแจ้งเตือน**<br>`/settings/notifications` | *(ไม่มีตาราง — การ์ด Toggle)* | `mst_notification_id ASC` | BE |
| **ตั้งค่าวันหยุดประจำปี**<br>`/settings/holidays` | ตารางหลัก | วันที่สร้าง (`created_date DESC`) → `mst_holiday_id DESC` | BE |
| **ข้อมูล Text File**<br>`/settings/textFile` | ตารางหลัก | `batchId DESC` — ไฟล์ล่าสุดก่อน *(ฟิลด์ภายใน)* | BE |
| **จัดการผู้ใช้งาน > จัดการผู้ใช้ระบบ**<br>`/settings/userManage` | ตารางหลัก | วันที่แก้ไขล่าสุด (`u.updated_date DESC`) *(ไม่ได้ใช้ `COALESCE` — แถวที่ไม่เคยแก้จะเป็น `NULL` อยู่ท้าย)* | BE |
| **จัดการผู้ใช้งาน > จัดการสิทธิ์การใช้งานระบบ**<br>`/settings/group-role` | ตารางหลัก | **สิทธิ์การใช้งานระบบ** (`roleName ASC`) → `role_id ASC` *(แสดงลูกศร sort ตั้งต้น)* | FE + BE |
| **จัดการผู้ใช้งาน > จัดการปลดล็อกผู้ใช้งาน (Website)**<br>`/settings/user-management/unblock-website` | ตารางหลัก | **วันที่ถูกล็อก** (`u.lock_date DESC`) | BE |
| **จัดการผู้ใช้งาน > จัดการผู้ใช้โมบาย**<br>`/settings/user-management/tenant-mobile` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `userId DESC` *(ฟิลด์ภายใน)* | BE |
| **ตั้งค่าการล็อกบัญชี**<br>`/settings/account-lock` | ตารางหลัก | **กลุ่มผู้ใช้** (`WEB` ก่อน `MOBILE`) → `policy_id ASC` | BE |
| **ตั้งค่าหน่วยงาน**<br>`/settings/organization` | ตารางหลัก | `orgId ASC` *(ฟิลด์ภายใน)* | FE + BE |
| **ตั้งค่าคำนำหน้าชื่อ**<br>`/settings/title` | ตารางหลัก | วันที่แก้ไขล่าสุด (`mt.updated_date DESC`) *(ไม่ได้ใช้ `COALESCE` — แถวที่ไม่เคยแก้จะเป็น `NULL` อยู่ท้าย)* | BE |

---

## 13. ข้อมูลหลักค่าประปาและกระแสไฟฟ้า

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **อัตราภาษีมูลค่าเพิ่ม**<br>`/masterWaterElectricityRate/vatRate/search` | ตารางหลัก | `vatId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลประเภทผู้ใช้บริการ**<br>`/masterWaterElectricityRate/serviceUserType/search` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `custTypeId DESC` *(ฟิลด์ภายใน)* | BE |
| **บันทึกข้อมูลผู้ใช้บริการ**<br>`/masterWaterElectricityRate/serviceUser/search` | ตารางหลัก | วันที่สร้าง (`createdDate DESC`) → `customerId DESC` *(ฟิลด์ภายใน)* | FE + BE |
| **บันทึกข้อมูลโซน**<br>`/masterWaterElectricityRate/zone/search` | ตารางหลัก | `zoneId DESC` (`az_id DESC`) *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลผู้ใช้บริการกับห้องพัก**<br>`/masterWaterElectricityRate/userRoomAll/search` | ตารางหลัก | **รหัสผู้ใช้บริการ** (`tenantCode ASC`) → ประเภท (`WATER` ก่อน `ELECTRIC`) → **เลขที่ห้อง** (`roomNo ASC`) → `customerServiceId ASC` | BE |

---

## 14. จัดการค่าน้ำประปา

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **บันทึกอัตราค่าน้ำประปา แบบคงที่**<br>`/waterManage/flatWater/search` | ตารางหลัก | `tariffId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกอัตราค่าน้ำประปา แบบก้าวหน้า**<br>`/waterManage/progressiveWater/search` | ตารางหลัก | `tariffId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลผู้ใช้บริการกับห้องพัก (เดิม)**<br>`/waterManage/serviceUserRoom/search` | ตารางหลัก | `customerServiceId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลผู้ใช้บริการกับห้องพัก (น้ำประปา)**<br>`/waterManage/userRoomWater/search` | ตารางหลัก | **รหัสผู้ใช้บริการ** (`tenantCode ASC`) → **เลขที่ห้อง** (`roomNo ASC`) → `customerServiceId ASC` | BE |
| **บันทึกข้อมูลห้องพักกับมิเตอร์น้ำประปา**<br>`/waterManage/roomWaterMeter/search` | ตารางหลัก | `customerServiceId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลโซนน้ำประปา**<br>`/waterManage/waterZone/search` | ตารางหลัก | `zoneId DESC` (`az_id DESC`) *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกเลขที่มิเตอร์น้ำประปา**<br>`/waterManage/meterRegistration/search` | ตารางหลัก | `meterId ASC` *(ฟิลด์ภายใน — น้อยไปมาก)* | BE |
| **รายงานการใช้น้ำประปา**<br>`/waterManage/waterChargeReport/search` | 2 แท็บ: พนักงาน / ร้านค้า (Tree Table) | **โซน** (`zoneName ASC`, แถวกลุ่ม) → **เลขที่มิเตอร์** (natural sort `meterNo ASC`) → `meterId ASC, customerServiceId ASC` | BE |
| **แสดงข้อมูลปริมาณการใช้น้ำประปาเพื่ออนุมัติ**<br>`/waterManage/waterUsageForApprove/search` | ตารางหลัก | `readingId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **พิมพ์ใบแจ้งค่าน้ำประปา**<br>`/waterManage/print-invoice/search` | ตารางหลัก | **วันที่ออกใบ** (`invoiceDate DESC`) → `invoiceProcessId DESC` | BE |
| **ตรวจสอบหนี้ค้างชำระ**<br>`/waterManage/waterOutstanding/search` | ตารางหลัก | **รหัสผู้ใช้บริการ** (`tenantCode ASC`) | BE |
| **รายงานสรุปค่าน้ำประปาประจำปี**<br>`/waterManage/annual-summary/search` | ตารางหลัก | **เดือน** เรียงตามปีงบประมาณคงที่ (ต.ค. → ก.ย.) + แถวรวมท้ายตาราง | BE |
| **รายงานยกเลิกใบแจ้งหนี้ค่าน้ำประปา**<br>`/waterManage/cancelledWaterInvoiceReport/search` | ตารางหลัก | **วันที่ยกเลิก** (`cancelDate DESC`) → **เลขที่ใบแจ้งหนี้** (`invoiceNo DESC`) | BE |

*(หมายเหตุ: เมนู `รายงานการใช้น้ำประปาของผู้รับบริการจาก กทท.` ถูกซ่อนและปิด route ตาม PATPMS-1124)*

---

## 15. จัดการค่าไฟฟ้า

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ตั้งค่าอัตรา FT**<br>`/electricity/ft-setup` | ตารางหลัก | **ปี** (`target_year DESC` — ปีล่าสุดก่อน) | FE |
| **บันทึกอัตราค่ากระแสไฟฟ้า แบบคงที่**<br>`/electricity/flat-rate` | ตารางหลัก | `electricTariffId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกอัตราค่ากระแสไฟฟ้า แบบก้าวหน้า**<br>`/electricity/progressive-rate` | ตารางหลัก | `electricTariffId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลผู้ใช้บริการกับห้องพัก (เดิม)**<br>`/electricity/serviceUserRoom/search` | ตารางหลัก | `customerServiceId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลผู้ใช้บริการกับห้องพัก (ไฟฟ้า)**<br>`/electricity/userRoomElectric/search` | ตารางหลัก | **รหัสผู้ใช้บริการ** (`tenantCode ASC`) → **เลขที่ห้อง** (`roomNo ASC`) → `customerServiceId ASC` | BE |
| **บันทึกข้อมูลห้องพักกับมิเตอร์กระแสไฟฟ้า**<br>`/electricity/roomElectricMeter/search` | ตารางหลัก | `customerServiceId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกข้อมูลโซนกระแสไฟฟ้า**<br>`/electricity/electric-zone` | ตารางหลัก | `zoneId DESC` (`az_id DESC`) *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **บันทึกเลขที่มิเตอร์**<br>`/electricity/meter-setup-latest` | ตารางหลัก | `meterId ASC` (`e_meter_id ASC`) *(ฟิลด์ภายใน — น้อยไปมาก)* | BE |
| **รายงานการใช้กระแสไฟฟ้า**<br>`/electricity/usage-report` | 2 แท็บ: พนักงาน / ร้านค้า (Tree Table) | **โซน** (`zoneName ASC`, แถวกลุ่ม) → **เลขที่มิเตอร์** (natural sort `meterNo ASC`) → `e_meter_id ASC, customer_service_id ASC` | BE |
| **แสดงข้อมูลปริมาณการใช้กระแสไฟฟ้าเพื่ออนุมัติ**<br>`/electricity/usage-info-for-approve` | ตารางหลัก | `recordId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **พิมพ์ใบแจ้งค่ากระแสไฟฟ้า**<br>`/electricity/print-invoice` | ตารางหลัก | **วันที่ออกใบ** (`invoiceDate DESC`) → `invoiceProcessId DESC` | BE |
| **ตรวจสอบหนี้ค้างชำระผู้ใช้ไฟฟ้า**<br>`/electricity/electricOutstanding` | ตารางหลัก | **รหัสผู้ใช้บริการ** (`tenantCode ASC`) | BE |
| **รายงานสรุปค่ากระแสไฟฟ้าประจำปี**<br>`/electricity/electricSummaryReport` | ตารางหลัก | **เดือน** เรียงตามปีงบประมาณคงที่ (ต.ค. → ก.ย.) + แถวรวมทั้งปีท้ายตาราง | BE |
| **รายงานยกเลิกใบแจ้งหนี้ค่ากระแสไฟฟ้า**<br>`/electricity/cancelledInvoiceReport/search` | ตารางหลัก | **วันที่ยกเลิก** (`cancelledAt` / `updated_date DESC`) → `invoiceProcessId DESC` | BE |

*(หมายเหตุ: เมนู `รายงานการใช้กระแสไฟฟ้าของผู้รับบริการจาก กทท.` ถูกซ่อนและปิด route ตาม PATPMS-1125)*

---

## 16. จัดการค่าเช่าโทรศัพท์

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **ข้อมูลการเช่าโทรศัพท์**<br>`/phoneRental/phoneRentalInfo/search` | ตารางหลัก | `telId DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **ข้อมูลโซนเช่าโทรศัพท์**<br>`/phoneRental/phoneRentalZone/search` | ตารางหลัก | `zoneId DESC` (`az_id DESC`) *(ฟิลด์ภายใน — ล่าสุดก่อน)* | BE |
| **ค่าใช้บริการโทรศัพท์**<br>`/phoneRental/phoneServiceCharge/search` | ตารางหลัก | `contractServiceId ASC` *(ฟิลด์ภายใน — น้อยไปมาก)* | BE |
| **ตรวจสอบหนี้ค้างชำระ**<br>`/phoneRental/phoneOutstanding/search` | ตารางหลัก | **รหัสผู้ใช้บริการ** (`tenantCode ASC`) | BE |
| **รายงานรายละเอียดการเช่าโทรศัพท์**<br>`/phoneRental/phoneRentalReport/search` | ตารางหลัก | `COALESCE(bill_id, -tel_id) DESC` *(ฟิลด์ภายใน — แถวที่มีบิลเรียง `bill_id DESC` ขึ้นก่อน, ยังไม่มีบิลอยู่ท้ายเรียง `tel_id ASC`)* | BE |

*(หมายเหตุ: เมนู `ใบแจ้งหนี้โทรศัพท์` ถูกซ่อนและปิด route)*

---

## 17. บริหารจัดการทรัพย์สินสำหรับผู้ใช้บริการ

| เมนู | ตาราง / แท็บ | Default Sort เริ่มต้น | แหล่งกำหนด |
| :--- | :--- | :--- | :---: |
| **การนัดหมาย**<br>`/assetManagement/appointment/search` | ตารางหลัก | วันที่สร้าง (`created_date DESC`) *(ฟิลด์ภายใน)*<br>*(หมายเหตุ: ถ้ากดล้าง sort จะสลับเป็น BE fallback: **วันที่นัดหมาย** `appointment_date DESC`)* | FE |
| **ติดต่อเจ้าหน้าที่**<br>`/assetManagement/contactStaff` | *(ไม่มี DataTable — คิวแชต)* | แท็บ `รอรับเรื่อง (WAITING)`: `created_date ASC` (รอนานสุดก่อน)<br>แท็บอื่นๆ: `last_message_date DESC` (ข้อความล่าสุดก่อน) | BE |
| **ตรวจสอบสัญญา**<br>`/assetManagement/contractVerification/search` | ตารางหลัก | `contract_id DESC` *(ฟิลด์ภายใน — ล่าสุดก่อน)* | FE + BE |
| **ตรวจสอบประวัติ**<br>`/assetManagement/HistoryCheck/search` | แท็บ 1: ค่าไฟฟ้า | `meterId ASC` (`e_meter_id ASC`) *(ฟิลด์ภายใน)* | BE |
| ↳ แท็บ 2: ค่าน้ำประปา | ตารางมิเตอร์น้ำ | `meterId ASC` (`meter_id ASC`) *(ฟิลด์ภายใน)* | BE |
| ↳ แท็บ 3: ค่าเช่าโทรศัพท์ | ตารางโทรศัพท์ | `COALESCE(bill_id, -tel_id) DESC` *(ฟิลด์ภายใน)* | BE |

---

## ข้อสังเกตสำคัญจากการตรวจทั้งระบบ

1. **ความแตกต่างของ Default Sort ในหมวดเดียวกัน (จุดที่อาจอยากปรับให้เป็นมาตรฐานเดียวกัน):**
   - **หมวดตั้งค่าระบบ:** ส่วนใหญ่เรียง `createdDate DESC`, มี 1 หน้าเรียง `COALESCE(updated_date, created_date) DESC` (วัตถุประสงค์สัญญาเช่า), 2 หน้าเรียง raw `updated_date DESC` (**จัดการผู้ใช้ระบบ**, **คำนำหน้าชื่อ** — ซึ่งไม่ได้ `COALESCE` ทำให้แถวที่เพิ่งสร้างและยังไม่เคยแก้ไขมีค่า `NULL` ไปอยู่ท้ายสุดใน SQL Server), บางหน้าเรียงตาม PK (`assetTypeId ASC`, `roomTypeId ASC`, `orgId ASC`, `newsId ASC`, `inv_prefix_id DESC`), และ 2 หน้าเรียงตามคอลัมน์ธุรกิจ (`group-role` เรียง `roleName ASC`, `invoiceProcessSubType` เรียง `invoiceTypeName ASC, isort ASC`)
   - **หมวดสาธารณูปโภค (ประปา/ไฟฟ้า/โทรศัพท์):** เมนูใหม่ (`userRoomAll`, `userRoomWater`, `userRoomElectric`, `outstanding`) เรียงตาม `tenantCode ASC` แต่เมนูเดิมหลายหน้ายังเรียงตาม PK (`tariffId DESC`, `customerServiceId DESC`, `zoneId DESC`, `meterId ASC`, `telId DESC`)
2. **จุดที่ FE กับ BE ไม่ตรงกันเมื่อผู้ใช้กดล้าง Sort (คลิกครั้งที่ 3):**
   - **ตั้งค่าข่าวประชาสัมพันธ์:** โหลดครั้งแรก FE ส่ง `newsId ASC` แต่พอล้าง sort → BE fallback เป็น `newsId DESC`
   - **การนัดหมาย:** โหลดครั้งแรก FE ส่ง `createdDate DESC` แต่พอล้าง sort → BE fallback เป็น `appointment_date DESC`
   - **ตั้งค่าประเภทย่อยใบแจ้งหนี้อื่นๆ / ตั้งค่าประเภทใบแจ้งหนี้:** โหลดครั้งแรก FE ส่ง `created_date DESC` แต่พอล้าง sort → BE fallback เป็น `invoice_type_name ASC` / `invoice_prefix ASC`
3. **จุดที่พึ่ง FE อย่างเดียว (ไม่มี BE default fallback):**
   - **บริษัทประกันภัย**, **Voucher (ประกันภัย)**, **ตั้งค่าอัตรา FT** — หากเรียก API โดยไม่ส่ง `paging.sort` จะไปเข้า `ORDER BY (SELECT NULL)` ใน `AbstractRepository`
4. **Repository ที่ใช้ `decorateRowNumSQL` โดยไม่มี `ORDER BY no` ชั้นนอก:**
   - หลายหน้า (เช่น ค้นหาทรัพย์สิน, ทะเบียนสัญญาเช่า, บริษัทประกัน, Voucher ประกัน, ตั้งค่าส่วนใหญ่, ประปา/ไฟฟ้า/โทรศัพท์ส่วนใหญ่) ใช้ `SELECT * FROM (SELECT ROW_NUMBER() OVER (ORDER BY ...) AS no, a.* FROM (...) a) aa WHERE 1=1 AND no BETWEEN ...` โดยไม่ได้ต่อ `ORDER BY no` ด้านนอก (ปกติ SQL Server มักคืนตามลำดับ index scan แต่ไม่การันตี 100% ในทุก execution plan)
