with Ada.Text_IO; use Ada.Text_IO;

package body Shop is

   --  Adds two amounts.
   function Add (A, B : Money) return Money is
   begin
      return A + B;
   end Add;

   function Discount (Amount : Money; Percent : Natural) return Money is
   begin
      return Amount - Amount * Money (Percent) / 100;
   end Discount;

   procedure Report (Total : Money) is
      procedure Line is
      begin
         Put_Line ("----");
      end Line;
   begin
      Line;
      Put_Line (Money'Image (Total));
      Line;
   end Report;

   procedure Reset (Cart : in out Basket) is
   begin
      Cart.Count := 0;
   end Reset;

end Shop;
